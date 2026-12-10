#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Checks system.json and the environment folders before anything is applied.

.DESCRIPTION
    Runs in job env-checks of .github/workflows/env-checks.yml on every pull request, and locally:
      pwsh -NoProfile -File scripts/test-system.ps1
    Prints PASS or FAIL per check and exits 1 when any check fails.

    - The slug, environment and deployable names follow the naming rules every template relies on.
    - Each deployable's hosting is one the templates know: containerapp (the default), staticwebapp, storagewebsite
      (the same static site on a storage account's static website) or own. This system keeps no App Service hosting
      (the kit's appservice): infra/ and octopus/ have no module and no step for it, so it is refused, and so is a
      standby region (environments[].standbyLocation), which only App Service apps had.
    - With a container app among the deployables, azure.registry names the system's registry (the seed creates one
      only for a system that needs it).
    - Each environment has a tier (nonprod or prod), a runtime identity from the seed and a folder
      environments/<env>/ with a versions.json object whose keys are deployables. A nodes.json there, which the
      deployments of the deployables with hosting own write, names only such deployables, each with at least one
      node that has an address.
      An addresses.json there, which the deployments of the deployables with hosting staticwebapp write, names only
      such deployables, each with an https address.
    - Each capability has a module: baseline is built in, every other one is infra/modules/<capability>.bicep.
    - employeeMiddleNames, where an environment has it, maps user names to middle names of 1 to 100 characters.
    - acceptanceTestsFilter, where a deployable has it, is a dotnet test filter (for example TestCategory=Smoke) on a
      deployable with an acceptance-test package.
    - octopus.approvers, where present, lists each person who may sign off once, by Octopus username or email address,
      without the system's service account; octopus.operator, where present, is a username.
    - system.pipelineSignOff, where present, is true or false. True lets the service account answer the system
      project's Sign-off (decision 0048). The service account is still not an entry of octopus.approvers.
    - github.app, where present (the system's own GitHub App), holds its id, slug, clientId and installationId, and
      nothing else: never a key.
    - A container deployable's own keys, where present, have the shape infra/ and octopus/ read: environments (the
      environments it exists in, the first one among them; a static site may name them too), alwaysOn and database
      (true or false), alwaysOnEnvironments (environments of the deployable, with alwaysOn true), cpu, settings and
      environmentSettings (environment variable to text), urlSetting, and secrets (name, env, generate; never a value).
    - azure.appEnvironment, where present (the system owns its Container Apps environment), has the seed's shape, and
      then no environment chooses a placement of its own.
#>
[CmdletBinding()]
param(
    [string] $Root = (Split-Path -Parent $PSScriptRoot)
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

$failures = [Collections.Generic.List[string]]::new()
function Test-Rule {
    param([string] $Name, [bool] $Condition, [string] $Detail = '')
    if ($Condition) {
        Write-Host "PASS $Name"
    }
    else {
        Write-Host "FAIL $Name$(if ($Detail) { ": $Detail" })"
        $failures.Add($Name)
    }
}

$system = Get-Content -LiteralPath (Join-Path $Root 'system.json') -Raw | ConvertFrom-Json -AsHashtable
$slug = [string] $system.system.slug
Test-Rule 'slug' ($slug -cmatch '^[a-z][a-z0-9]{2,9}$') "'$slug' must be 3 to 10 lowercase letters and digits, starting with a letter"

# Who signs off (octopus/approvers.tf): octopus.approvers, the people in the space team "<slug> approvers" by Octopus
# username or email address ([] or left out: only automation signs off), and octopus.operator, the operator identity
# that answers a sign-off with a recorded reason ("ai-ops" when left out).
if ($system.octopus.ContainsKey('approvers')) {
    $approvers = $system.octopus.approvers
    $valid = $approvers -is [array] -and @($approvers | Where-Object { $_ -isnot [string] -or $_ -cnotmatch '^\S(?:.*\S)?$' }).Count -eq 0
    Test-Rule 'octopus.approvers' $valid 'a list of Octopus usernames or email addresses ([] when only automation signs off)'
    if ($valid) {
        $logins = @($approvers | ForEach-Object { $_.ToLowerInvariant() })
        Test-Rule 'octopus.approvers each once' (@($logins | Select-Object -Unique).Count -eq $logins.Count) 'a username or email address appears twice (Octopus compares them without case)'
        Test-Rule 'octopus.approvers without the service account' ($logins -notcontains "$slug-github") "$slug-github applies the configuration; the people who sign off are others"
    }
}
if ($system.octopus.ContainsKey('operator')) {
    Test-Rule 'octopus.operator' ($system.octopus.operator -is [string] -and $system.octopus.operator -cmatch '^\S(?:.*\S)?$') 'the Octopus username of the operator identity, for example ai-ops'
}

# github.app (set-system-github-app.ps1 of the kit writes it): the system's own GitHub App, which the Octopus steps
# and the workflows then act as in this repository. Identifiers only: the App's key is the repository secret
# SYSTEM_APP_PRIVATE_KEY and never in this file. Without github.app the system uses the stored token (secret
# OCTOPUS_GITHUB_TOKEN), as before the App existed.
if ($system.ContainsKey('github')) {
    $app = if ($system.github -is [Collections.IDictionary]) { $system.github['app'] } else { $null }
    $valid = $app -is [Collections.IDictionary] -and
        @($app.Keys | Where-Object { $_ -cnotin 'id', 'slug', 'clientId', 'installationId' }).Count -eq 0 -and
        "$($app['id'])" -cmatch '^[1-9][0-9]*$' -and "$($app['installationId'])" -cmatch '^[1-9][0-9]*$' -and
        $app['slug'] -is [string] -and $app['slug'] -cmatch '^[a-z0-9](?:[a-z0-9-]{0,32}[a-z0-9])?$' -and
        $app['clientId'] -is [string] -and $app['clientId'] -cmatch '^[A-Za-z0-9._-]{8,40}$'
    Test-Rule 'github.app' $valid 'the system''s own GitHub App: id and installationId (numbers), slug and clientId (texts) and nothing else; never a key'
}

$deployableNames = @($system.deployables | ForEach-Object { [string] $_.name })
Test-Rule 'deployables present' ($deployableNames.Count -gt 0)
foreach ($name in $deployableNames) {
    # Azure names carry it: ca-<slug>-<env>-<deployable> has at most 32 characters, hyphens inside but not doubled.
    Test-Rule "deployable $name name" ($name -cmatch '^[a-z](?:[a-z0-9]|-(?=[a-z0-9])){1,9}$') 'lowercase letters, digits and inner hyphens, 2 to 10'
    Test-Rule "deployable $name is not 'system'" ($name -cne 'system') 'the Octopus project <slug>-system is the environments project'
}
Test-Rule 'deployable names unique' (@($deployableNames | Select-Object -Unique).Count -eq $deployableNames.Count)

# deployables[].pipelineSignOff (decision 0048): true lets the system's service account <slug>-github answer that
# deployable's Sign-off too, as a member of the team "<slug> pipeline sign-off" (octopus/approvers.tf); a
# workflow of this repository then promotes it with a reason naming its run. Every other deployable keeps a person's
# or the operator's sign-off. system.pipelineSignOff is the same switch for the system project, which is not a deployable.
foreach ($deployable in @($system.deployables | Where-Object { $_ -is [Collections.IDictionary] -and $_.ContainsKey('pipelineSignOff') })) {
    Test-Rule "deployable $($deployable.name) pipelineSignOff" ($deployable.pipelineSignOff -is [bool]) 'true or false: whether the service account may answer the Sign-off of this deployable (decision 0048)'
}
if ($system.system.ContainsKey('pipelineSignOff')) {
    Test-Rule 'system.pipelineSignOff' ($system.system.pipelineSignOff -is [bool]) 'true or false: whether the service account may answer the Sign-off of the system project (decision 0048)'
}
# system.pipelineSignOffMembers (decision 0057): Octopus usernames of further service accounts that join the team
# "<slug> pipeline sign-off" (octopus/approvers.tf), while the system project or a deployable has pipelineSignOff. A
# person signs off through octopus.approvers; the system's own <slug>-github is a member already.
if ($system.system.ContainsKey('pipelineSignOffMembers')) {
    $members = $system.system.pipelineSignOffMembers
    $valid = $members -is [array] -and $members.Count -ge 1 -and $members.Count -le 10 -and @($members | Where-Object { $_ -isnot [string] -or $_ -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$' }).Count -eq 0
    Test-Rule 'system.pipelineSignOffMembers' $valid 'a list of 1 to 10 Octopus usernames of service accounts (letters, digits, . _ -)'
    if ($valid) {
        $names = @($members | ForEach-Object { $_.ToLowerInvariant() })
        Test-Rule 'system.pipelineSignOffMembers each once, without the system''s own account' (@($names | Select-Object -Unique).Count -eq $names.Count -and $names -notcontains "$slug-github") "an account appears twice, or is $slug-github, which is a member of the team already"
        Test-Rule 'system.pipelineSignOffMembers not among octopus.approvers' (@($names | Where-Object { @($system.octopus['approvers']) -contains $_ }).Count -eq 0) 'an account of the pipeline team is not also an approver of every project'
        $pipelineAsked = (@($system.deployables | Where-Object { $_ -is [Collections.IDictionary] -and $_['pipelineSignOff'] -eq $true }).Count -gt 0) -or ($system.system['pipelineSignOff'] -eq $true)
        Test-Rule 'system.pipelineSignOffMembers with pipelineSignOff' $pipelineAsked 'the team exists only while the system project or a deployable asks for pipelineSignOff'
    }
}
# system.azureExcludeDeployables (#542): names of deployables infra/ omits from Azure while they stay in
# system.json for Octopus (octopus/ does not read this key). Each name must be a deployable that is not retired.
if ($system.system.ContainsKey('azureExcludeDeployables')) {
    $excluded = $system.system.azureExcludeDeployables
    $deployableNames = @($system.deployables | ForEach-Object { [string] $_.name })
    $valid = $excluded -is [array] -and $excluded.Count -ge 1 -and $excluded.Count -le 50 -and
        @($excluded | Where-Object { $_ -isnot [string] -or $deployableNames -cnotcontains $_ }).Count -eq 0 -and
        @($excluded | Select-Object -Unique).Count -eq $excluded.Count
    Test-Rule 'system.azureExcludeDeployables' $valid "a list of 1 to 50 deployable names from system.json, each once: $($deployableNames -join ', ')"
    if ($valid) {
        $retiredExcluded = @($system.deployables | Where-Object { $excluded -ccontains [string] $_.name -and $_['retired'] -eq $true } | ForEach-Object { [string] $_.name })
        Test-Rule 'system.azureExcludeDeployables without retired' ($retiredExcluded.Count -eq 0) "retired already omits Azure ($($retiredExcluded -join ', ')); use one or the other"
    }
}
foreach ($deployable in @($system.deployables)) {
    # Optional: the dotnet test filter of the acceptance tests after a deployment (variable AcceptanceTests.Filter),
    # conditions <property><operator><value> (operators = != ~ !~) joined by & or |, parentheses allowed. Without it
    # the full suite runs; a filter that matches no test fails the step "Acceptance tests".
    if ($deployable.ContainsKey('acceptanceTestsFilter')) {
        $filter = $deployable.acceptanceTestsFilter
        $terms = @(if ($filter -is [string]) { ($filter -replace '[()]', ' ') -split '[&|]' | ForEach-Object { $_.Trim() } })
        $valid = $filter -is [string] -and $filter -cmatch '^\S(?:[^\r\n]*\S)?$' -and $terms.Count -gt 0 -and
            @($terms | Where-Object { $_ -cnotmatch '^[A-Za-z]+\s*(?:!=|!~|=|~)\s*[^\s=~!&|()](?:[^&|()]*[^\s&|()])?$' }).Count -eq 0
        Test-Rule "deployable $($deployable.name) acceptanceTestsFilter" ($valid -and [string] $deployable['acceptanceTestsPackage'] -ne '') 'a dotnet test filter such as TestCategory=Smoke (conditions <property><operator><value> with = != ~ !~, joined by & or |), on a deployable with acceptanceTestsPackage'
    }
}

# azure.appEnvironment (the seed's output with the demo file's azure.appEnvironment "system"): the system's one Container
# Apps environment, which every environment runs its container apps in (infra/main.bicep). It carries what the
# templates read, and the environments then choose no placement of their own: no appLocation, no
# sharesAppEnvironmentWith. Its apps run on Container Apps, the system's (containerapp) or the application's own
# (own); the dashboard (staticwebapp) is a static site that needs no Container Apps environment and may stand next
# to them.
if ($system.azure.ContainsKey('appEnvironment')) {
    $appEnvironment = $system.azure.appEnvironment
    $shape = $appEnvironment -is [Collections.IDictionary] -and
        @('name', 'id', 'resourceGroup', 'location', 'defaultDomain' | Where-Object { -not ($appEnvironment.ContainsKey($_) -and $appEnvironment[$_] -is [string] -and $appEnvironment[$_]) }).Count -eq 0
    Test-Rule 'azure.appEnvironment' $shape 'the seed output: name, id, resourceGroup, location and defaultDomain of the system Container Apps environment'
    # mode (the demo file's azure.appEnvironmentMode): standard, or express for an Azure Container Apps express
    # environment; left out by a seed older than the choice, which made a standard one.
    Test-Rule 'azure.appEnvironment mode' (-not ($appEnvironment -is [Collections.IDictionary]) -or -not $appEnvironment.ContainsKey('mode') -or @('standard', 'express') -ccontains [string] $appEnvironment.mode) 'standard or express'
    if ($shape) {
        Test-Rule 'azure.appEnvironment id' ([string] $appEnvironment.id -cmatch "^/subscriptions/[^/]+/resourceGroups/$([regex]::Escape([string] $appEnvironment.resourceGroup))/providers/Microsoft\.App/managedEnvironments/$([regex]::Escape([string] $appEnvironment.name))$") 'the resource ID of a managed environment named name, in resourceGroup'
    }
    foreach ($environment in @($system.environments)) {
        foreach ($key in 'appLocation', 'sharesAppEnvironmentWith') {
            Test-Rule "environment $($environment.name) without $key" (-not $environment.ContainsKey($key)) "with azure.appEnvironment every environment runs in the system's Container Apps environment; remove $key"
        }
    }
    foreach ($deployable in @($system.deployables)) {
        Test-Rule "deployable $($deployable.name) on Container Apps" (-not $deployable.ContainsKey('hosting') -or $deployable.hosting -cin 'containerapp', 'own', 'staticwebapp', 'storagewebsite') "with azure.appEnvironment every app is a container app (containerapp or own), next to a staticwebapp or storagewebsite dashboard at most; '$($deployable['hosting'])' has no place in it"
    }
}

# Where a deployable runs: infra/main.bicep and octopus/main.tf have a module and an "Update deployable" step per
# hosting, and a value they do not know would get neither. "own": the application brings its runtime (infra/ has
# nothing for it; its project runs the deploy.ps1 and verify.ps1 of its release's package). No "appservice": this
# system's templates leave the kit's App Service hosting out.
$hostings = @('containerapp', 'staticwebapp', 'storagewebsite', 'own')
foreach ($deployable in @($system.deployables)) {
    if ($deployable.ContainsKey('hosting')) {
        Test-Rule "deployable $($deployable.name) hosting" ($hostings -ccontains [string] $deployable.hosting) "'$($deployable.hosting)' is not one of $($hostings -join ', ') (containerapp when left out)"
    }
}
# A container deployable's own keys (infra/main.bicep and modules/containerapps.bicep read them; all optional):
#   environments         the environments it exists in (the others get none of its resources, and its Octopus
#                        lifecycle has only these); the system's first environment is among them, because every
#                        release starts there
#   alwaysOn             true: one replica that never scales to zero (a background service)
#   alwaysOnEnvironments the environments in which alwaysOn applies (in the others the app scales to zero); left
#                        out: every environment the deployable exists in
#   database             false: no SQL connection string
#   cpu                  0.5, 1, 1.5 or 2 vCPU, with twice as many GiB (the environment's appCpu when left out)
#   environmentCpu       { "<environment>": "<cpu>" }: the cpu of one environment, over cpu there (same values as cpu)
#   settings             { "<environment variable>": "<text>" }, in every environment
#   environmentSettings  { "<environment>": { "<environment variable>": "<text>" } }, on top of settings there
#   urlSetting           the environment variable that gets the app's own public address
#   secrets              [{ "name", "env", "generate" }]: environment variable <env> from the vault secret
#                        <deployable>-<name>. The operator writes its value to the vault (the kit's
#                        set-demo-secret.ps1); with "generate": true the deployment generates it. Never a value here.
$environmentNamesDeclared = @($system.environments | ForEach-Object { [string] $_.name })
$containerKeys = @('environments', 'alwaysOn', 'alwaysOnEnvironments', 'database', 'cpu', 'environmentCpu', 'settings', 'environmentSettings', 'urlSetting', 'secrets', 'dashboardLink', 'environmentHosting')
$variableName = '^[A-Za-z_][A-Za-z0-9_]{0,254}$'
# Set by the template itself, by Container Apps, or by Update deployable (the ui feature-toggle client identifier).
$reservedVariables = @('ConnectionStrings__SqlConnectionString', 'OTEL_SERVICE_NAME', 'APPLICATIONINSIGHTS_CONNECTION_STRING', 'Octopus__FeatureFlags__ClientIdentifier')
function Test-VariableName {
    param($Name)
    return $Name -is [string] -and $Name -cmatch $variableName -and $reservedVariables -cnotcontains $Name -and $Name -cnotmatch '^CONTAINER_APP_'
}
function Test-SettingMap {
    # An object of environment variable names to text.
    param($Map)
    if ($Map -isnot [Collections.IDictionary]) { return $false }
    return @($Map.GetEnumerator() | Where-Object { -not (Test-VariableName $_.Key) -or $_.Value -isnot [string] }).Count -eq 0
}
# The vault's own secrets (infra/modules/keyvault.bicep): a deployable's secret may not take one of their names.
$vaultSecretNames = [Collections.Generic.List[string]] @('sql-admin-password', 'sql-connection-string')
# deployables[].retired (decision 0058): true takes a container deployable out of every environment (infra/ makes
# nothing for it, octopus/ keeps only its project, disabled, with its releases and deployments). The deployable stays
# in this list for that project, needs no environments, secrets or port, and no environment pins a version of it.
foreach ($deployable in @($system.deployables | Where-Object { $_.ContainsKey('retired') })) {
    $name = [string] $deployable.name
    Test-Rule "deployable $name retired" ($deployable.retired -is [bool]) 'true or false'
    if ($deployable.retired -eq $true) {
        Test-Rule "deployable $name retired on a container app" (-not $deployable.ContainsKey('hosting') -or $deployable.hosting -ceq 'containerapp') 'only a container deployable can be retired'
        Test-Rule "deployable $name retired is not the only deployable" (@($system.deployables | Where-Object { $_['retired'] -ne $true }).Count -gt 0) 'a system keeps at least one deployable that is not retired'
        Test-Rule "deployable $name retired without pipelineSignOff" ($deployable['pipelineSignOff'] -ne $true) 'a retired deployable has no Sign-off to answer'
    }
}
foreach ($deployable in @($system.deployables)) {
    $name = [string] $deployable.name
    if ($deployable['retired'] -eq $true) { continue }
    $used = @($containerKeys | Where-Object { $deployable.ContainsKey($_) })
    if ($used.Count -eq 0) { continue }
    $isContainer = -not $deployable.ContainsKey('hosting') -or $deployable.hosting -ceq 'containerapp'
    # A static site may name its environments too (the dashboard in the first environment only, where the
    # subscription's 10 Free Static Web Apps are used up: jpcom, 2026-10-08). The other keys are a container app's.
    $staticWithEnvironments = $deployable['hosting'] -cin 'staticwebapp', 'storagewebsite' -and ($used -join ',') -cmatch '^environments(,environmentHosting)?$|^environmentHosting(,environments)?$'
    if (-not $staticWithEnvironments) {
        Test-Rule "deployable $name $($used -join ', ') on a container app" $isContainer "these keys apply to hosting containerapp only (environments also to staticwebapp and storagewebsite); $name has hosting '$($deployable['hosting'])'"
        if (-not $isContainer) { continue }
    }

    # deployables[].environmentHosting: for a static site, { "<env>": "storagewebsite" } hosts it in that environment on a
    # storage account's static website (infra/main.bicep), where the Free Static Web Apps of the subscription are used up.
    if ($deployable.ContainsKey('environmentHosting')) {
        $byEnvironment = $deployable.environmentHosting
        $validHosting = $deployable['hosting'] -ceq 'staticwebapp' -and $byEnvironment -is [Collections.IDictionary] -and $byEnvironment.Count -gt 0 -and
            @($byEnvironment.GetEnumerator() | Where-Object { $environmentNamesDeclared -cnotcontains $_.Key -or $_.Value -cne 'storagewebsite' }).Count -eq 0
        Test-Rule "deployable $name environmentHosting" $validHosting 'only for a staticwebapp deployable: an object of environments of system.json to "storagewebsite"'
    }

    $here = $environmentNamesDeclared
    if ($deployable.ContainsKey('environments')) {
        $listed = $deployable.environments
        $valid = $listed -is [array] -and $listed.Count -gt 0 -and @($listed | Where-Object { $_ -isnot [string] -or $environmentNamesDeclared -cnotcontains $_ }).Count -eq 0 -and
            @($listed | Select-Object -Unique).Count -eq $listed.Count
        Test-Rule "deployable $name environments" $valid "a list of environments of system.json, each once: $($environmentNamesDeclared -join ', ')"
        if ($valid) {
            Test-Rule "deployable $name environments with the first" ($listed -ccontains $environmentNamesDeclared[0]) "every release starts in $($environmentNamesDeclared[0]): it must be among the deployable's environments"
            $here = @($listed)
        }
    }
    if ($staticWithEnvironments) { continue }
    foreach ($key in 'alwaysOn', 'database') {
        if ($deployable.ContainsKey($key)) { Test-Rule "deployable $name $key" ($deployable[$key] -is [bool]) 'true or false' }
    }
    if ($deployable.ContainsKey('alwaysOnEnvironments')) {
        $kept = $deployable.alwaysOnEnvironments
        $valid = $kept -is [array] -and $kept.Count -gt 0 -and @($kept | Where-Object { $_ -isnot [string] -or $here -cnotcontains $_ }).Count -eq 0 -and
            @($kept | Select-Object -Unique).Count -eq $kept.Count
        Test-Rule "deployable $name alwaysOnEnvironments" $valid "a list of the deployable's environments, each once: $($here -join ', ')"
        Test-Rule "deployable $name alwaysOnEnvironments with alwaysOn" ($deployable['alwaysOn'] -eq $true) 'alwaysOnEnvironments says where "alwaysOn": true applies: it needs that key'
    }
    if ($deployable.ContainsKey('cpu')) {
        Test-Rule "deployable $name cpu" ($deployable.cpu -is [string] -and @('0.5', '1', '1.5', '2') -ccontains $deployable.cpu) 'one of "0.5", "1", "1.5", "2" (vCPU, as text; the memory is twice as many GiB)'
    }
    if ($deployable.ContainsKey('environmentCpu')) {
        $perEnvironment = $deployable.environmentCpu
        $valid = $perEnvironment -is [Collections.IDictionary] -and $perEnvironment.Count -gt 0 -and @($perEnvironment.GetEnumerator() | Where-Object { $here -cnotcontains $_.Key -or $_.Value -isnot [string] -or @('0.5', '1', '1.5', '2') -cnotcontains $_.Value }).Count -eq 0
        Test-Rule "deployable $name environmentCpu" $valid "an object of environment ($($here -join ', ')) to one of ""0.5"", ""1"", ""1.5"", ""2"" (vCPU, as text)"
    }

    # A page of this app that the system's dashboard leads to, in every environment the app exists in: the words of
    # the link, and the path under the app's address there (scripts/deploy-staticwebapp.ps1 writes it into the
    # dashboard's topology as environments[].pages).
    if ($deployable.ContainsKey('dashboardLink')) {
        $link = $deployable.dashboardLink
        $valid = $link -is [Collections.IDictionary] -and @($link.Keys | Where-Object { @('text', 'path') -cnotcontains $_ }).Count -eq 0 -and
            $link['text'] -is [string] -and $link['text'].Trim().Length -ge 1 -and $link['text'].Length -le 40 -and $link['text'] -ceq $link['text'].Trim() -and
            $link['path'] -is [string] -and $link['path'] -cmatch '^/(?!/)[A-Za-z0-9._~!$&''()*+,;=:@%/?#-]*$'
        Test-Rule "deployable $name dashboardLink" $valid 'an object { "text": the words of the link (1 to 40 characters, no space at either end), "path": a path under the app''s address that starts with one / (for example "/" or "/scorecard") }; no other key'
    }

    # Every environment variable has one source: a setting (settings, with environmentSettings on top), the app's own
    # address (urlSetting) or a secret.
    $settingNames = [Collections.Generic.List[string]]::new()
    if ($deployable.ContainsKey('settings')) {
        $valid = Test-SettingMap $deployable.settings
        Test-Rule "deployable $name settings" $valid 'an object of environment variable names (letters, digits and _, not one the template sets itself) to text'
        if ($valid) { $settingNames.AddRange([string[]] @($deployable.settings.Keys)) }
    }
    if ($deployable.ContainsKey('environmentSettings')) {
        $perEnvironment = $deployable.environmentSettings
        $valid = $perEnvironment -is [Collections.IDictionary] -and @($perEnvironment.GetEnumerator() | Where-Object { $here -cnotcontains $_.Key -or -not (Test-SettingMap $_.Value) }).Count -eq 0
        Test-Rule "deployable $name environmentSettings" $valid "an object of environment ($($here -join ', ')) to an object of environment variable names to text"
        if ($valid) { foreach ($map in $perEnvironment.Values) { $settingNames.AddRange([string[]] @($map.Keys)) } }
    }
    $sources = [Collections.Generic.List[string]] @($settingNames | Select-Object -Unique)
    if ($deployable.ContainsKey('urlSetting')) {
        Test-Rule "deployable $name urlSetting" (Test-VariableName $deployable.urlSetting) 'the name of the environment variable that gets the app''s own public address'
        $sources.Add([string] $deployable.urlSetting)
    }
    if ($deployable.ContainsKey('secrets')) {
        $secrets = $deployable.secrets
        $valid = $secrets -is [array] -and @($secrets | Where-Object {
                $_ -isnot [Collections.IDictionary] -or @($_.Keys | Where-Object { @('name', 'env', 'generate') -cnotcontains $_ }).Count -gt 0 -or
                $_['name'] -isnot [string] -or $_['name'] -cnotmatch '^[a-z0-9](?:[a-z0-9-]{0,58}[a-z0-9])?$' -or $_['name'] -cmatch '--' -or
                -not (Test-VariableName $_['env']) -or ($_.ContainsKey('generate') -and $_.generate -isnot [bool])
            }).Count -eq 0
        Test-Rule "deployable $name secrets" $valid 'a list of { "name": lowercase letters, digits and inner hyphens (up to 60), "env": the environment variable, "generate": true or false }; no other key: a secret''s value never goes into system.json'
        if ($valid) {
            $secretNames = @($secrets | ForEach-Object { [string] $_.name })
            Test-Rule "deployable $name secret names unique" (@($secretNames | Select-Object -Unique).Count -eq $secretNames.Count -and $secretNames -cnotcontains 'sql-connection-string') 'each name once, and not sql-connection-string (the app''s own reference to the database)'
            foreach ($secret in $secrets) {
                $vaultName = "$name-$($secret.name)"
                Test-Rule "deployable $name secret $($secret.name) vault name" ($vaultSecretNames -cnotcontains $vaultName) "the vault already has a secret $vaultName (the template's own, or another deployable's)"
                $vaultSecretNames.Add($vaultName)
                $sources.Add([string] $secret.env)
            }
        }
    }
    $twice = @($sources | Group-Object -CaseSensitive | Where-Object Count -gt 1 | ForEach-Object Name)
    Test-Rule "deployable $name environment variables have one source" ($twice.Count -eq 0) "set by more than one of settings, urlSetting and secrets: $($twice -join ', ')"
}

# A container app's image comes from the system's registry (azure.registry { name, loginServer }, from the seed). A
# system whose deployables all run on Static Web Apps has no registry, and no azure.registry.
if (@($system.deployables | Where-Object { -not $_.ContainsKey('hosting') -or $_.hosting -ceq 'containerapp' }).Count -gt 0) {
    Test-Rule 'azure.registry' ($system.azure.ContainsKey('registry') -and $system.azure.registry -is [Collections.IDictionary] -and $system.azure.registry['name'] -and $system.azure.registry['loginServer']) 'a container app needs azure.registry { name, loginServer }: the seed creates the registry for a system with a container app (new-demo-seed.ps1)'
}
# A static site is the dashboard of the system's apps: the first deployable is the app the checks and the operator
# scripts ask, so it is never the static site.
if (@($system.deployables).Count -gt 0) {
    # A storage website (deployables[].environmentHosting) records its address like a Static Web App: the step sets the
    # output Url before it ends, so "Record address" writes environments/<env>/addresses.json.
    $deployScript = Get-Content -LiteralPath (Join-Path $Root 'scripts/deploy-staticwebapp.ps1') -Raw
    Test-Rule 'storage website deployment sets the output Url' ($deployScript -cmatch '(?s)Publish-StorageWebsite -Account.*?Set-OctopusVariable -name ''Url'' -value \$url\s+exit 0') 'the storagewebsite branch of scripts/deploy-staticwebapp.ps1 must set Url before it ends'
    Test-Rule 'first deployable is an app' (@($system.deployables)[0]['hosting'] -cnotin 'staticwebapp', 'storagewebsite') 'the first deployable is the system''s first app; add a static site after it'
}
# The Free plan of Static Web Apps exists in these regions only (system.staticLocation; centralus when left out).
if ($system.system.ContainsKey('staticLocation')) {
    $staticRegions = @('westus2', 'centralus', 'eastus2', 'westeurope', 'eastasia')
    Test-Rule 'system staticLocation' ($staticRegions -ccontains [string] $system.system.staticLocation) "'$($system.system.staticLocation)' is not one of $($staticRegions -join ', ')"
}

$environmentNames = @($system.environments | ForEach-Object { [string] $_.name })
Test-Rule 'environments present' ($environmentNames.Count -gt 0)
Test-Rule 'environment names unique' (@($environmentNames | Select-Object -Unique).Count -eq $environmentNames.Count)

$modules = Join-Path $Root 'infra' 'modules'
foreach ($environment in $system.environments) {
    $name = [string] $environment.name
    Test-Rule "environment $name name" ($name -cmatch '^[a-z][a-z0-9]{1,7}$') 'lowercase letters and digits, 2 to 8'
    Test-Rule "environment $name tier" (@('nonprod', 'prod') -ccontains [string] $environment.tier)
    Test-Rule "environment $name runtime identity" (@($system.azure.identities.apps | Where-Object { $_.environment -eq $name }).Count -eq 1) 'the seed creates one per planned environment; re-run it for a new name'

    # Placement: sharesAppEnvironmentWith names an earlier environment of the same tier that hosts its own apps; a moved or
    # shared placement adds a 5-character suffix to the app names (ca-<slug>-<env>-<deployable>-xxxx, at most 32).
    $index = [array]::IndexOf($environmentNames, $name)
    if ($environment.ContainsKey('sharesAppEnvironmentWith')) {
        $hostName = [string] $environment.sharesAppEnvironmentWith
        $hostEntry = @($system.environments | Where-Object { $_.name -eq $hostName })[0]
        Test-Rule "environment $name shares $hostName" ($null -ne $hostEntry -and [array]::IndexOf($environmentNames, $hostName) -lt $index -and $hostEntry.tier -eq $environment.tier -and -not $hostEntry.ContainsKey('sharesAppEnvironmentWith') -and -not $environment.ContainsKey('appLocation')) 'an earlier environment of the same tier that hosts its own apps; no appLocation of its own'
    }
    # secretsFrom: the operator secrets of this environment are seeded from another environment of the same tier
    # (scripts/apply-environment.ps1), so both are in the same resource group and the tier's deploy identity reads both.
    if ($environment.ContainsKey('secretsFrom')) {
        $sourceEntry = @($system.environments | Where-Object { $_.name -eq [string] $environment.secretsFrom })[0]
        Test-Rule "environment $name secretsFrom" ($null -ne $sourceEntry -and $sourceEntry.name -ne $name -and $sourceEntry.tier -eq $environment.tier) 'another environment of the same tier'
    }
    if ($environment.ContainsKey('sharesAppEnvironmentWith') -or $environment.ContainsKey('appLocation')) {
        foreach ($deployableName in $deployableNames) {
            Test-Rule "environment $name app name length ($deployableName)" (("ca-$slug-$name-$deployableName-xxxx").Length -le 32) 'slug, environment and deployable too long for a suffixed container app name (32 characters)'
        }
    }

    # A standby region ran the App Service apps a second time: without App Service hosting there is nothing to put
    # there. The capability "frontdoor" is an endpoint in the system's profile (azure.frontDoor).
    Test-Rule "environment $name without standbyLocation" (-not $environment.ContainsKey('standbyLocation')) 'a standby region holds App Service apps, which this system does not have; remove standbyLocation'
    if (@($environment.capabilities) -contains 'frontdoor') {
        Test-Rule "environment $name Front Door profile" ($system.azure.ContainsKey('frontDoor') -and $system.azure.frontDoor['profile'] -and $system.azure.frontDoor['resourceGroup']) 'capability frontdoor needs azure.frontDoor { resourceGroup, profile } (the seed creates the profile)'
    }

    # Demo data, optional: user name -> middle name for the system step "Set employee middle names";
    # dbo.Employee.MiddleName holds at most 100 characters.
    if ($environment.ContainsKey('employeeMiddleNames')) {
        $middleNames = $environment.employeeMiddleNames
        $valid = $middleNames -is [Collections.IDictionary] -and @($middleNames.GetEnumerator() | Where-Object {
                [string]::IsNullOrWhiteSpace($_.Key) -or $_.Value -isnot [string] -or [string]::IsNullOrWhiteSpace($_.Value) -or $_.Value.Length -gt 100
            }).Count -eq 0
        Test-Rule "environment $name employee middle names" $valid 'an object of user name to middle name, 1 to 100 characters each'
    }

    # Optional: how long, in seconds, the step "Update deployable" keeps measuring availability after the new revision is
    # ready (30 when left out: the full window). A shorter tail in the first environment makes a deployment there
    # faster and its measurement shorter; uat and prod keep the full one.
    if ($environment.ContainsKey('availabilityTailSeconds')) {
        $tail = $environment.availabilityTailSeconds
        Test-Rule "environment $name availabilityTailSeconds" ($tail -is [long] -and $tail -ge 5 -and $tail -le 30) 'a whole number of seconds from 5 to 30 (30 when left out)'
    }

    foreach ($capability in @($environment.capabilities)) {
        $known = $capability -eq 'baseline' -or (Test-Path -LiteralPath (Join-Path $modules "$capability.bicep"))
        Test-Rule "environment $name capability $capability" $known "no module infra/modules/$capability.bicep"
    }

    $versionsFile = Join-Path $Root 'environments' $name 'versions.json'
    if (-not (Test-Path -LiteralPath $versionsFile)) {
        Test-Rule "environment $name versions.json" $false "missing $versionsFile (start it as {})"
        continue
    }
    $versions = Get-Content -LiteralPath $versionsFile -Raw | ConvertFrom-Json -AsHashtable
    $unknown = @($versions.Keys | Where-Object { $deployableNames -notcontains $_ })
    Test-Rule "environment $name versions.json keys" ($unknown.Count -eq 0) "unknown deployables: $($unknown -join ', ')"
    # A deployable with "environments" exists only there: another environment cannot pin a version of it.
    # A retired deployable exists in none.
    $elsewhere = @($system.deployables | Where-Object { $versions.ContainsKey([string] $_.name) -and ($_['retired'] -eq $true -or ($_.ContainsKey('environments') -and $_.environments -is [array] -and $_.environments -cnotcontains $name)) } | ForEach-Object { [string] $_.name })
    if ($elsewhere.Count -gt 0) { Test-Rule "environment $name versions.json pins only its own deployables" $false "$($elsewhere -join ', ') do not exist in $name (deployables[].environments, or retired)" }

    # nodes.json: what each deployable with hosting "own" reported as its nodes when it was last verified here. The
    # step "Record nodes" writes it (scripts/record-nodes.ps1, which checks every field); this rule keeps a
    # change made by pull request from breaking the dashboard, which reads it (scripts/deploy-staticwebapp.ps1).
    $nodesFile = Join-Path $Root 'environments' $name 'nodes.json'
    if (Test-Path -LiteralPath $nodesFile) {
        $recorded = try { Get-Content -LiteralPath $nodesFile -Raw | ConvertFrom-Json -AsHashtable -NoEnumerate } catch { $null }
        Test-Rule "environment $name nodes.json" ($recorded -is [Collections.IDictionary]) 'a JSON object of deployable to its nodes'
        if ($recorded -is [Collections.IDictionary]) {
            $ownNames = @($system.deployables | Where-Object { $_['hosting'] -ceq 'own' } | ForEach-Object { [string] $_.name })
            $strangers = @($recorded.Keys | Where-Object { $ownNames -cnotcontains $_ })
            Test-Rule "environment $name nodes.json keys" ($strangers.Count -eq 0) "not deployables with hosting own: $($strangers -join ', ')"
            foreach ($key in @($recorded.Keys | Where-Object { $ownNames -ccontains $_ })) {
                $entry = $recorded[$key]
                $nodes = $null
                if ($entry -is [Collections.IDictionary] -and $entry.Contains('nodes')) { $nodes = $entry['nodes'] }
                $valid = $nodes -is [array] -and $nodes.Count -gt 0 -and
                    @($nodes | Where-Object { $_ -isnot [Collections.IDictionary] -or $_['url'] -isnot [string] -or $_['url'] -cnotmatch '^https?://[^\s/]+' }).Count -eq 0
                Test-Rule "environment $name nodes.json $key" $valid 'nodes: a list of at least one node, each with "url", an absolute http or https address (the deployment of the deployable writes this entry)'
            }
        }
    }

    # addresses.json: the address Azure assigned to each static site (hosting "staticwebapp") in this environment. The
    # step "Record address" writes it (scripts/record-address.ps1, which checks every field); this rule keeps a change
    # made by pull request from leaving a file that step cannot read back.
    $addressesFile = Join-Path $Root 'environments' $name 'addresses.json'
    if (Test-Path -LiteralPath $addressesFile) {
        $addresses = try { Get-Content -LiteralPath $addressesFile -Raw | ConvertFrom-Json -AsHashtable -NoEnumerate } catch { $null }
        Test-Rule "environment $name addresses.json" ($addresses -is [Collections.IDictionary]) 'a JSON object of deployable to its address'
        if ($addresses -is [Collections.IDictionary]) {
            $staticNames = @($system.deployables | Where-Object { $_['hosting'] -ceq 'staticwebapp' } | ForEach-Object { [string] $_.name })
            $strangers = @($addresses.Keys | Where-Object { $staticNames -cnotcontains $_ })
            Test-Rule "environment $name addresses.json keys" ($strangers.Count -eq 0) "not deployables with hosting staticwebapp: $($strangers -join ', ')"
            foreach ($key in @($addresses.Keys | Where-Object { $staticNames -ccontains $_ })) {
                $entry = $addresses[$key]
                $valid = $entry -is [Collections.IDictionary] -and $entry['url'] -is [string] -and $entry['url'] -cmatch '^https://[^\s/@:?#]+$' -and $entry['url'].Length -le 200
                Test-Rule "environment $name addresses.json $key" $valid 'an object with "url", an absolute https address of at most 200 characters (the deployment of the deployable writes this entry)'
            }
        }
    }
}

# Optional: the size of a tier's App Service plan, { "<tier>": "F1" | "B1" } (F1, the Free plan, when left out).
if ($system.system.ContainsKey('planSku')) {
    $sizes = $system.system.planSku
    $valid = $sizes -is [Collections.IDictionary] -and @($sizes.GetEnumerator() | Where-Object { @('nonprod', 'prod') -cnotcontains $_.Key -or @('F1', 'B1') -cnotcontains $_.Value }).Count -eq 0
    Test-Rule 'system.planSku' $valid 'an object of tier (nonprod, prod) to F1 or B1'
}

# Optional: the generation of the environments' databases (infra/main.bicep); raising it replaces each database with a
# new, empty one, the only way from a Basic database back to the free offer.
if ($system.system.ContainsKey('sqlGeneration')) {
    $generation = $system.system.sqlGeneration
    Test-Rule 'system.sqlGeneration' (($generation -is [int] -or $generation -is [long]) -and [long] $generation -ge 1) 'a whole number, 1 or more (raised by one to replace every database with a new, empty one)'
}

# Optional: pages outside the system's apps that every environment's dashboard leads to (scripts/deploy-staticwebapp.ps1
# writes them into environments[].pages): the words and an absolute https address.
if ($system.system.ContainsKey('links')) {
    $links = @($system.system.links)
    $valid = $system.system.links -is [array] -and $links.Count -ge 1 -and $links.Count -le 10 -and
        @($links | Where-Object {
                $_ -isnot [Collections.IDictionary] -or @($_.Keys | Where-Object { @('text', 'url') -cnotcontains $_ }).Count -gt 0 -or
                $_['text'] -isnot [string] -or $_['text'].Trim().Length -lt 1 -or $_['text'].Length -gt 40 -or $_['text'] -cne $_['text'].Trim() -or
                $_['url'] -isnot [string] -or $_['url'] -cnotmatch '^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~!$&''()*+,;=:@%/?#-]*)?$'
            }).Count -eq 0
    Test-Rule 'system.links' $valid 'a list of 1 to 10 objects { "text": the words of the link (1 to 40 characters, no space at either end), "url": an absolute https address }; no other key'
}

# Optional: the environments with the llama.cpp model server (infra/own/main.bicep), and the container deployables that
# call it: { "environments": [ "<name>" ], "consumers": [ { "deployable", "env", "urlEnv" } ] }.
# environments: each a declared environment (the server runs in the Container Apps environment of that one's apps, so the
# one that owns it: infra/own/main.bicep builds it in tdd only).
# consumers: each a container deployable that declares a secret of its own (so it has an identity of its own); in the
# environments above it gets the vault secret llm-api-key as the variable env (a Key Vault reference, infra/main.bicep)
# and the server's address as the variable urlEnv (infra/own/main.bicep).
if ($system.system.ContainsKey('llm')) {
    $llm = $system.system.llm
    $names = @($system.environments | ForEach-Object { [string] $_.name })
    $valid = $llm -is [Collections.IDictionary] -and @($llm.Keys | Where-Object { @('environments', 'consumers') -cnotcontains $_ }).Count -eq 0 -and
        $llm['environments'] -is [array] -and @($llm['environments'] | Where-Object { $_ -isnot [string] -or $names -cnotcontains $_ }).Count -eq 0
    Test-Rule 'system.llm' $valid 'an object { "environments": [ names of declared environments ], "consumers": [ { "deployable", "env", "urlEnv" } ] }; no other key'
    if ($valid -and $llm.ContainsKey('consumers')) {
        $withSecrets = @($system.deployables | Where-Object {
                (-not $_.ContainsKey('hosting') -or $_.hosting -ceq 'containerapp') -and $_['retired'] -ne $true -and @($_['secrets'] | Where-Object { $_ }).Count -gt 0
            } | ForEach-Object { [string] $_.name })
        $consumers = $llm.consumers
        $valid = $consumers -is [array] -and @($consumers | Where-Object {
                $_ -isnot [Collections.IDictionary] -or @($_.Keys | Where-Object { @('deployable', 'env', 'urlEnv') -cnotcontains $_ }).Count -gt 0 -or
                $withSecrets -cnotcontains $_['deployable'] -or -not (Test-VariableName $_['env']) -or -not (Test-VariableName $_['urlEnv']) -or $_['env'] -ceq $_['urlEnv']
            }).Count -eq 0
        Test-Rule 'system.llm consumers' $valid 'a list of { "deployable": a container deployable with secrets of its own, "env": the variable for the API key, "urlEnv": the variable for the address }; no other key'
    }
}

# Optional: control-plane actions the stacks' deny assignment lets through (apply-environment.ps1), such as
# "Microsoft.App/jobs/start/action". Azure takes at most 200, and no wildcard that would open writes or deletes.
if ($system.system.ContainsKey('denyExcludedActions')) {
    $actions = @($system.system.denyExcludedActions)
    $valid = $system.system.denyExcludedActions -is [array] -and $actions.Count -ge 1 -and $actions.Count -le 200 -and
        @($actions | Where-Object { $_ -isnot [string] -or $_ -notmatch '^Microsoft\.[A-Za-z]+(/[A-Za-z]+)+/action$' }).Count -eq 0
    Test-Rule 'system.denyExcludedActions' $valid 'a list of 1 to 200 actions of the form Microsoft.<Provider>/<type>/.../action, without wildcards'
}

if ($system.azure.ContainsKey('frontDoor') -and $system.azure.frontDoor.ContainsKey('dormant')) {
    Test-Rule 'azure.frontDoor.dormant' ($system.azure.frontDoor.dormant -is [bool]) 'true or false (set-demo-frontdoor.ps1 writes it)'
}

foreach ($folder in Get-ChildItem -Path (Join-Path $Root 'environments') -Directory) {
    Test-Rule "folder environments/$($folder.Name) is declared" ($environmentNames -contains $folder.Name) 'add it to system.json or remove the folder'
}

# CAP-014 (issue #786): every step script directly under scripts/ stops on errors. Same rule as the capability
# check, on the working tree, so a missing preamble fails at pull-request time instead of after a merge.
foreach ($stepScript in Get-ChildItem -LiteralPath $PSScriptRoot -Filter '*.ps1' -File) {
    $text = Get-Content -LiteralPath $stepScript.FullName -Raw
    Test-Rule "step script $($stepScript.Name) stops on errors" ($text -match "ErrorActionPreference = 'Stop'" -and $text -match 'PSNativeCommandUseErrorActionPreference = \$true') "$($stepScript.Name) lacks the step-script preamble CAP-014 requires (`$ErrorActionPreference = 'Stop' and `$PSNativeCommandUseErrorActionPreference = `$true)"
}

# Issue #789: every step script directly under scripts/ opens with the standard header, so the shell picks pwsh, the
# engine refuses to run under an older version, and every variable miss and null member is an error from line one.
foreach ($stepScript in Get-ChildItem -LiteralPath $PSScriptRoot -Filter '*.ps1' -File) {
    $head = @(Get-Content -LiteralPath $stepScript.FullName -TotalCount 5)
    $full = Get-Content -LiteralPath $stepScript.FullName -Raw
    $missing = @(
        if (@(Get-Content -LiteralPath $stepScript.FullName -TotalCount 1)[0] -cne '#!/usr/bin/env pwsh') { 'the #!/usr/bin/env pwsh first line' }
        if ($head -cnotcontains '#Requires -Version 7.4') { 'a #Requires -Version 7.4 line in the first 5 lines' }
        if ($full -notmatch 'Set-StrictMode -Version Latest') { 'Set-StrictMode -Version Latest' }
    )
    Test-Rule "step script $($stepScript.Name) has the standard header" ($missing.Count -eq 0) "$($stepScript.Name) is missing $($missing -join ', ')"
}

# Pipeline standard (docs/pipeline-standard.md): every active deployable and every listed pipeline repository names a
# standard version that exists as std/<version>.json.
$standards = @(Get-ChildItem -LiteralPath (Join-Path $Root 'std') -Filter 'std-v*.json' -ErrorAction SilentlyContinue | ForEach-Object { $_.BaseName })
foreach ($deployable in @($system['deployables'] | Where-Object { -not ($_.ContainsKey('retired') -and $_['retired']) })) {
    $declared = if ($deployable.ContainsKey('pipelineStandard')) { $deployable['pipelineStandard'] } else { '' }
    Test-Rule "deployable $($deployable['name']) names a pipeline standard" ($standards -contains $declared) "set pipelineStandard to one of: $($standards -join ', ')"
}
$pipelineRepositories = if ($system.ContainsKey('pipelineRepositories')) { @($system['pipelineRepositories']) } else { @() }
foreach ($repo in $pipelineRepositories) {
    $declared = if ($repo.ContainsKey('pipelineStandard')) { $repo['pipelineStandard'] } else { '' }
    Test-Rule "pipeline repository $($repo['repository']) names a pipeline standard" ($standards -contains $declared) "set pipelineStandard to one of: $($standards -join ', ')"
}

if ($failures.Count -gt 0) {
    Write-Host "$($failures.Count) check(s) failed."
    exit 1
}
Write-Host 'All system checks passed.'

# ConvertTo-Topology container-app deployables (#556): env-checks already runs this file; keep the proof here so
# workflows/ need not change. Each child that fails only sets $LASTEXITCODE and ends the child, so this script
# exits with it (#774). Set first: strict mode, and a child that passes without exit, leave it unset otherwise.
$global:LASTEXITCODE = 0
& (Join-Path $PSScriptRoot 'test-deploy-staticwebapp.ps1')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# Select-DeliveryDeployable omits azureExcludeDeployables and retired (#577): same reason as above.
& (Join-Path $PSScriptRoot 'test-write-delivery.ps1')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# Deprecated aisf/fworker/fwrunner removal helpers (#575 compute, #578 leftovers): env-checks already runs this
# file; keep the proof here so workflows/ need not change.
& (Join-Path $PSScriptRoot 'test-apply-environment.ps1')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# Get-SuccessfulVersion (CAP-037) skips pull-request prerelease versions (#774): same reason as above.
& (Join-Path $PSScriptRoot 'test-capability-rollback-window.ps1')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# Get-UnbuiltEnvironment: a declared environment the system never deployed waits for its first deployment (staging,
# Dec 9 2026): same reason as above.
& (Join-Path $PSScriptRoot 'test-capability-unbuilt-environment.ps1')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# The restore point of a first deployment (staging, Dec 9 2026): no backup yet is no failure when nothing runs there yet.
& (Join-Path $PSScriptRoot 'test-record-restore-point.ps1')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# Every Octopus read of the status workflows has a timeout and bounded retries (#1282): same reason as above.
& (Join-Path $PSScriptRoot 'test-octopus-reads.ps1')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# Smoke test and rollback of static sites (pipeline standard rollout step 6): same reason as above.
& (Join-Path $PSScriptRoot 'test-static-revert.ps1')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# Superseded queued tdd deployments (tdd queue throughput, pipeline standard rollout): same reason as above.
& (Join-Path $PSScriptRoot 'test-supersede-queued-deployments.ps1')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
