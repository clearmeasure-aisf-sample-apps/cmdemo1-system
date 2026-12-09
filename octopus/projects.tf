# The projects. <slug>-system applies infra/ to an environment (its releases are commits of this repository, packaged
# by job system-release); <slug>-<deployable> deploys one app release (created by the app repository's release
# workflow). The step scripts live in ../scripts and are read here, so a script change reaches Octopus on the next push.

resource "octopusdeploy_project" "system" {
  name                              = "${local.slug}-system"
  slug                              = "${local.slug}-system"
  description                       = "Environments of ${local.system.system.name}: each release is a commit of ${local.repository}; a deployment applies infra/ to one environment as a deployment stack."
  project_group_id                  = octopusdeploy_project_group.system.id
  lifecycle_id                      = octopusdeploy_lifecycle.system.id
  tenanted_deployment_participation = "Untenanted"
  default_guided_failure_mode       = "Off"
}

# A retired deployable (system.json deployables[].retired) keeps its project, disabled, so its releases and
# deployments stay as delivery history: this resource takes both kinds, and nothing below takes the retired.
resource "octopusdeploy_project" "deployable" {
  for_each = merge(local.deployables, local.retired_deployables)

  name                              = "${local.slug}-${each.key}"
  slug                              = "${local.slug}-${each.key}"
  description                       = contains(keys(local.retired_deployables), each.key) ? "Retired deployable ${each.key} from ${local.system.system.githubOrg}/${each.value.repository}: in no environment; kept for its releases and deployments (system.json deployables[].retired, decision 0058)." : "Deployable ${each.key} from ${local.system.system.githubOrg}/${each.value.repository}: pin, migrate, update, verify."
  is_disabled                       = contains(keys(local.retired_deployables), each.key)
  project_group_id                  = octopusdeploy_project_group.system.id
  lifecycle_id                      = contains(keys(local.restricted_deployables), each.key) ? octopusdeploy_lifecycle.deployable[each.key].id : octopusdeploy_lifecycle.system.id
  tenanted_deployment_participation = "Untenanted"
  default_guided_failure_mode       = "Off"
}

# ---------------------------------------------------------------- <slug>-system

resource "octopusdeploy_process" "system" {
  project_id = octopusdeploy_project.system.id
}

# Every environment but the first: the step excludes the first instead of naming the others, because a release keeps
# the process as it was when the release was created. A release made before an environment existed then still stops
# at the sign-off when it is promoted there.
# Systems synced while the step had a count keep their step instead of losing it and getting a new one.
moved {
  from = octopusdeploy_process_step.system_sign_off[0]
  to   = octopusdeploy_process_step.system_sign_off
}

resource "octopusdeploy_process_step" "system_sign_off" {
  process_id            = octopusdeploy_process.system.id
  name                  = "Sign-off"
  type                  = "Octopus.Manual"
  excluded_environments = [octopusdeploy_environment.this[local.first_environment].id]

  execution_properties = {
    "Octopus.Action.RunOnServer"                       = "false"
    "Octopus.Action.Manual.Instructions"               = "Sign off #{Octopus.Project.Name} #{Octopus.Release.Number} for #{Octopus.Environment.Name}: check the earlier environments, then Proceed with a note, or Abort."
    "Octopus.Action.Manual.ResponsibleTeamIds"         = local.system_sign_off_team_ids
    "Octopus.Action.Manual.BlockConcurrentDeployments" = "False"
  }
}

# Pipeline standard D2 (step 13): which release the environment runs before this one changes it, and that release's
# commit (scripts/environment-rollback.ps1; the commit is the resource group tag "Record applied release" writes).
resource "octopusdeploy_process_step" "system_restore_point" {
  process_id     = octopusdeploy_process.system.id
  name           = "Record restore point"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/environment-rollback.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

resource "octopusdeploy_process_step" "system_apply" {
  process_id     = octopusdeploy_process.system.id
  name           = "Apply environment"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  packages = {
    system = {
      package_id           = "${local.slug}-system"
      feed_id              = local.built_in_feed_id
      acquisition_location = "Server"
      properties = {
        Extract       = "True"
        Purpose       = ""
        SelectionMode = "immediate"
      }
    }
  }

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [local.github_token_functions, file("${path.module}/../scripts/apply-environment.ps1")])
    "OctopusUseBundledTooling"           = "False"
  }
}

resource "octopusdeploy_process_step" "system_verify" {
  process_id     = octopusdeploy_process.system.id
  name           = "Verify environment"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/verify-environment.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# Last on success: records this release and its commit as the next deployment's restore point (never fails the
# deployment; scripts/environment-rollback.ps1).
resource "octopusdeploy_process_step" "system_record_applied" {
  process_id     = octopusdeploy_process.system.id
  name           = "Record applied release"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/environment-rollback.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# Pipeline standard D10 (step 13): on failure only, the restore point's commit applied again (its own infra/ and
# scripts/apply-environment.ps1, from GitHub with the system's token: variables.tf token_steps), then verified. A
# failure before the restore point (the sign-off) reverts nothing. The failed deployment stays Failed.
resource "octopusdeploy_process_step" "system_revert" {
  process_id     = octopusdeploy_process.system.id
  name           = "Revert environment"
  type           = "Octopus.AzurePowerShell"
  condition      = "Failure"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [local.github_token_functions, file("${path.module}/../scripts/environment-rollback.ps1")])
    "OctopusUseBundledTooling"           = "False"
  }
}

# The kit's decision 0018: a "verify-" step right after the revert. Skips when nothing was reverted, fails when the
# revert failed, else runs scripts/verify-environment.ps1 (embedded as a script block: it has a param block).
resource "octopusdeploy_process_step" "system_verify_revert" {
  process_id     = octopusdeploy_process.system.id
  name           = "Verify environment revert"
  type           = "Octopus.AzurePowerShell"
  condition      = "Failure"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [file("${path.module}/../scripts/environment-rollback.ps1"), "$rbVerify = {", file("${path.module}/../scripts/verify-environment.ps1"), "}", "& $rbVerify"])
    "OctopusUseBundledTooling"           = "False"
  }
}

# Only where an environment declares employeeMiddleNames in system.json, and only in those environments: the demo data
# (scripts/set-employee-middle-names.ps1, variable Employee.MiddleNames), after the apply.
resource "octopusdeploy_process_step" "system_middle_names" {
  count = length(local.middle_name_environments) > 0 ? 1 : 0

  process_id     = octopusdeploy_process.system.id
  name           = "Set employee middle names"
  type           = "Octopus.AzurePowerShell"
  environments   = [for name in local.middle_name_environments : octopusdeploy_environment.this[name].id]
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/set-employee-middle-names.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

resource "octopusdeploy_process_steps_order" "system" {
  process_id = octopusdeploy_process.system.id
  steps = concat(
    [octopusdeploy_process_step.system_sign_off.id],
    [octopusdeploy_process_step.system_restore_point.id],
    [octopusdeploy_process_step.system_apply.id],
    [for step in octopusdeploy_process_step.system_middle_names : step.id],
    [octopusdeploy_process_step.system_verify.id],
    [octopusdeploy_process_step.system_record_applied.id],
    [octopusdeploy_process_step.system_revert.id],
    [octopusdeploy_process_step.system_verify_revert.id],
  )
}

# ---------------------------------------------------------------- <slug>-<deployable>

resource "octopusdeploy_process" "deployable" {
  for_each = local.deployables

  project_id = octopusdeploy_project.deployable[each.key].id
}

resource "octopusdeploy_process_step" "sign_off" {
  for_each = local.deployables

  process_id            = octopusdeploy_process.deployable[each.key].id
  name                  = "Sign-off"
  type                  = "Octopus.Manual"
  excluded_environments = [octopusdeploy_environment.this[local.first_environment].id]

  execution_properties = {
    "Octopus.Action.RunOnServer"                       = "false"
    "Octopus.Action.Manual.Instructions"               = "Sign off #{Octopus.Project.Name} #{Octopus.Release.Number} for #{Octopus.Environment.Name}: check the earlier environments, then Proceed with a note, or Abort."
    "Octopus.Action.Manual.ResponsibleTeamIds"         = local.sign_off_team_ids[each.key]
    "Octopus.Action.Manual.BlockConcurrentDeployments" = "False"
  }
}

# Prod tier: the restore point of the database before the release changes anything (scripts/record-restore-point.ps1).
# The step excludes the nonprod environments instead of naming the prod ones, and is in the process from the start: a
# release keeps the process of its creation, so a release made before prod existed still records its restore point
# there. (Such a release also records one in a nonprod environment added after it, which only adds a log line.)
resource "octopusdeploy_process_step" "restore_point" {
  for_each = local.migrated_deployables

  process_id            = octopusdeploy_process.deployable[each.key].id
  name                  = "Record restore point"
  type                  = "Octopus.AzurePowerShell"
  excluded_environments = [for name in local.nonprod_environments : octopusdeploy_environment.this[name].id]
  worker_pool_id        = local.worker_pool_id
  container             = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/record-restore-point.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# Desired state first: the new version is committed to environments/<env>/versions.json before anything changes;
# step "Revert pin" puts the previous version back when a later step fails.
resource "octopusdeploy_process_step" "pin" {
  for_each = local.deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Pin version"
  type           = "Octopus.Script"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [local.github_token_functions, file("${path.module}/../scripts/pin-version.ps1")])
    "OctopusUseBundledTooling"           = "False"
  }
}

resource "octopusdeploy_process_step" "migrate" {
  for_each = local.migrated_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Migrate database"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  packages = {
    database = {
      package_id           = each.value.databasePackage
      feed_id              = local.built_in_feed_id
      acquisition_location = "Server"
      properties = {
        Extract       = "True"
        Purpose       = ""
        SelectionMode = "immediate"
      }
    }
  }

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/migrate-database.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# The tables of the database as they are after the migration and the seeder (columns, keys, references, row counts) go
# to environments/<env>/database.json on main, which the dashboard's database view is drawn from (decision 0040). A
# step of its own, as "Record nodes" is: it receives the GitHub credential (variables.tf, token_steps), has no package
# and runs nothing of the application's; the names it reads from the database are text it checks before it commits
# (scripts/record-database-schema.ps1). It reads now because the database is awake now.
resource "octopusdeploy_process_step" "record_schema" {
  for_each = local.schema_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Record database schema"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [local.github_token_functions, file("${path.module}/../scripts/record-database-schema.ps1")])
    "OctopusUseBundledTooling"           = "False"
  }
}

# Outside the acceptance-test environments: the demo employees from the app's own seeder (scripts/seed-demo-employees.ps1),
# an explicit test of the data loader assembly in the release's acceptance-test package. It only inserts what is missing,
# so it runs on every deployment; in the acceptance-test environments ZDataLoader loads the same employees.
resource "octopusdeploy_process_step" "seed_demo_employees" {
  for_each = local.seeded_deployables

  process_id = octopusdeploy_process.deployable[each.key].id
  name       = "Seed demo employees"
  type       = "Octopus.AzurePowerShell"
  # The test environments excluded, not the others named: a release made before an environment existed seeds it too.
  excluded_environments = [for name in local.test_environments : octopusdeploy_environment.this[name].id]
  worker_pool_id        = local.worker_pool_id
  container             = local.container

  packages = {
    tests = {
      package_id           = each.value.acceptanceTestsPackage
      feed_id              = local.built_in_feed_id
      acquisition_location = "Server"
      properties = {
        Extract       = "True"
        Purpose       = ""
        SelectionMode = "immediate"
      }
    }
  }

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/seed-demo-employees.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# Acceptance tests, in the environments with "acceptanceTests": true only: the full suite, or the tests of the
# deployable's acceptanceTestsFilter. "Prepare test runner" starts with "Migrate database" and pulls the test image
# meanwhile. The test steps stand before the failure rollback ("Revert deployable", "Verify revert", "Revert pin"),
# so a failed test runs that rollback: a container deployable puts the previous image back and verifies it, a
# deployable with hosting "own" runs its deploy.ps1/verify.ps1 for the version before, and then the pin goes back.
# A failed test fails the deployment, which blocks its promotion.
resource "octopusdeploy_process_step" "prepare_tests" {
  for_each = local.tested_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Prepare test runner"
  type           = "Octopus.Script"
  start_trigger  = "StartWithPrevious"
  environments   = [for name in local.test_environments : octopusdeploy_environment.this[name].id]
  worker_pool_id = local.worker_pool_id
  container      = local.test_container

  execution_properties = {
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/prepare-test-runner.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

resource "octopusdeploy_process_step" "open_test_database" {
  for_each = local.tested_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Open test database"
  type           = "Octopus.AzurePowerShell"
  environments   = [for name in local.test_environments : octopusdeploy_environment.this[name].id]
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/open-test-database.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

resource "octopusdeploy_process_step" "acceptance_tests" {
  for_each = local.tested_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Acceptance tests"
  type           = "Octopus.Script"
  environments   = [for name in local.test_environments : octopusdeploy_environment.this[name].id]
  worker_pool_id = local.worker_pool_id
  container      = local.test_container

  packages = {
    tests = {
      package_id           = each.value.acceptanceTestsPackage
      feed_id              = local.built_in_feed_id
      acquisition_location = "Server"
      properties = {
        Extract       = "True"
        Purpose       = ""
        SelectionMode = "immediate"
      }
    }
  }

  execution_properties = {
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/run-acceptance-tests.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# Whenever the database was opened for the tests, also after they failed.
resource "octopusdeploy_process_step" "close_test_database" {
  for_each = local.tested_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Close test database"
  type           = "Octopus.AzurePowerShell"
  condition      = "Variable"
  environments   = [for name in local.test_environments : octopusdeploy_environment.this[name].id]
  worker_pool_id = local.worker_pool_id
  container      = local.container

  properties = {
    "Octopus.Step.ConditionVariableExpression" = "#{if Octopus.Action[Open test database].Output.Opened}True#{/if}"
  }

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/close-test-database.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

resource "octopusdeploy_process_step" "update" {
  for_each = local.container_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Update deployable"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/update-deployable.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# Static deployables (the health dashboard): the release's zip (package <slug>-<deployable> in the built-in feed,
# extracted) onto the Static Web App the stack created, with the topology.json the step writes into it
# (scripts/deploy-staticwebapp.ps1).
resource "octopusdeploy_process_step" "deploy_staticwebapp" {
  for_each = local.static_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Update deployable"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  packages = {
    site = {
      package_id           = "${local.slug}-${each.key}"
      feed_id              = local.built_in_feed_id
      acquisition_location = "Server"
      properties = {
        Extract       = "True"
        Purpose       = ""
        SelectionMode = "immediate"
      }
    }
  }

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [local.github_token_functions, local.storage_website_functions, file("${path.module}/../scripts/deploy-staticwebapp.ps1")])
    "OctopusUseBundledTooling"           = "False"
  }
}

locals {
  storage_website_functions = file("${path.module}/../scripts/deploy-storagewebsite.ps1")
}

# Hosting "storagewebsite": the same script and package, with the upload of scripts/deploy-storagewebsite.ps1 joined in.
resource "octopusdeploy_process_step" "deploy_storagewebsite" {
  for_each = local.storage_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Update deployable"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  packages = {
    site = {
      package_id           = "${local.slug}-${each.key}"
      feed_id              = local.built_in_feed_id
      acquisition_location = "Server"
      properties = {
        Extract       = "True"
        Purpose       = ""
        SelectionMode = "immediate"
      }
    }
  }

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [local.github_token_functions, local.storage_website_functions, file("${path.module}/../scripts/deploy-staticwebapp.ps1")])
    "OctopusUseBundledTooling"           = "False"
  }
}

# hosting "own": the application's own deploy.ps1 and verify.ps1, from the package its release carries (the content of
# the application repository's deploy/ folder), run as the tier's deploy identity. Same step names as every other
# deployable, so the lifecycle, the pin and the checks read alike. These steps run code from the application's
# repository and do not receive GitHub.Token (variables.tf, token_steps). "Verify deployable" hands the nodes the
# application reported to "Record nodes" (below) as text, in its output variables.
resource "octopusdeploy_process_step" "deploy_own" {
  for_each = local.own_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Update deployable"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  packages = {
    app = {
      package_id           = "${local.slug}-${each.key}"
      feed_id              = local.built_in_feed_id
      acquisition_location = "Server"
      properties = {
        Extract       = "True"
        Purpose       = ""
        SelectionMode = "immediate"
      }
    }
  }

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/invoke-application.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

resource "octopusdeploy_process_step" "verify_own" {
  for_each = local.own_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Verify deployable"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  packages = {
    app = {
      package_id           = "${local.slug}-${each.key}"
      feed_id              = local.built_in_feed_id
      acquisition_location = "Server"
      properties = {
        Extract       = "True"
        Purpose       = ""
        SelectionMode = "immediate"
      }
    }
  }

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/invoke-application.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# The nodes the application reported go to environments/<env>/nodes.json on main in a step of their own, right after
# "Verify deployable". That step runs the application's verify.ps1 and receives no GitHub.Token; this one receives it
# (variables.tf, token_steps) and runs nothing of the application's: it has no package, and all it reads of the
# application is the text "Verify deployable" left in its output variables, which it checks before it commits
# (scripts/record-nodes.ps1).
resource "octopusdeploy_process_step" "record_nodes" {
  for_each = local.own_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Record nodes"
  type           = "Octopus.Script"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [local.github_token_functions, file("${path.module}/../scripts/record-nodes.ps1")])
    "OctopusUseBundledTooling"           = "False"
  }
}

# Runs only when an earlier step failed, before "Revert pin": the application's deploy.ps1 again, with the version the
# environment ran before. Nothing of the system's applies an application's own runtime, so without this step a failed
# verification would leave the environment on the release that failed while versions.json names the one before
# (principle 002). Container deployables have the matching steps below (revert_container / verify_container_revert).
resource "octopusdeploy_process_step" "revert_own" {
  for_each = local.own_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Revert deployable"
  type           = "Octopus.AzurePowerShell"
  condition      = "Failure"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  packages = {
    app = {
      package_id           = "${local.slug}-${each.key}"
      feed_id              = local.built_in_feed_id
      acquisition_location = "Server"
      properties = {
        Extract       = "True"
        Purpose       = ""
        SelectionMode = "immediate"
      }
    }
  }

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/invoke-application.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# Container deployables: on failure only, before "Revert pin", put the previous image back with the same script as
# "Update deployable" (scripts/update-deployable.ps1), using Pin version's PreviousVersion. Revert pin alone would
# leave the new image serving while versions.json names the one before (long-lived tdd/uat/prod; principle 002).
resource "octopusdeploy_process_step" "revert_container" {
  for_each = local.container_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Revert deployable"
  type           = "Octopus.AzurePowerShell"
  condition      = "Failure"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/update-deployable.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# A rollback is verified like an update (the kit's decision 0018, which the platform reads from the process: a step after
# "Revert deployable" whose slug starts with "verify-", that waits for it and runs when the deployment has failed).
# Right after "Revert deployable", on failure only: the application's verify.ps1 with the version the environment ran
# before. It asks whether the environment runs the version versions.json will name once "Revert pin" has run, also
# after a revert that failed (it then says that the revert failed, and fails whatever verify.ps1 answers: "Revert
# deployable" tells it in its output variable Reverted). It runs the application's script, so it receives no
# GitHub.Token (variables.tf, token_steps), and the script is stopped after 15 minutes: it stands before "Revert pin",
# and a verify.ps1 that hangs must not keep the pin from being put back (scripts/invoke-application.ps1). Octopus
# makes the slug from the name: "Verify revert" is verify-revert.
resource "octopusdeploy_process_step" "verify_revert" {
  for_each = local.own_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Verify revert"
  type           = "Octopus.AzurePowerShell"
  condition      = "Failure"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  packages = {
    app = {
      package_id           = "${local.slug}-${each.key}"
      feed_id              = local.built_in_feed_id
      acquisition_location = "Server"
      properties = {
        Extract       = "True"
        Purpose       = ""
        SelectionMode = "immediate"
      }
    }
  }

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/invoke-application.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# Container deployables: right after "Revert deployable", on failure only. Same decision 0018 slug (verify-revert).
# scripts/verify-environment.ps1 checks that the previous image tag is on the app and that its health path answers.
resource "octopusdeploy_process_step" "verify_container_revert" {
  for_each = local.container_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Verify revert"
  type           = "Octopus.AzurePowerShell"
  condition      = "Failure"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/verify-environment.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# The nodes the verified revert reported go to environments/<env>/nodes.json, as "Record nodes" records those of an
# update: the deploy.ps1 of the release that failed put the version before back and may have changed what it runs on,
# and the record says what runs. On failure only, right after "Verify revert"; like "Record nodes" it receives
# GitHub.Token, has no package and runs nothing of the application's (scripts/record-nodes.ps1).
resource "octopusdeploy_process_step" "record_reverted_nodes" {
  for_each = local.own_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Record nodes after revert"
  type           = "Octopus.Script"
  condition      = "Failure"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [local.github_token_functions, file("${path.module}/../scripts/record-nodes.ps1")])
    "OctopusUseBundledTooling"           = "False"
  }
}

# Every deployable the system's infra/ creates is verified through the stack's outputs; one with hosting "own"
# verifies itself (verify_own above).
resource "octopusdeploy_process_step" "verify" {
  for_each = { for name, d in local.deployables : name => d if !contains(keys(local.own_deployables), name) }

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Verify deployable"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/verify-environment.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# Smoke and rollback of static sites run in every environment. The rollback was proven in tdd first (pipeline standard
# rollout step 6, Nov 29 2026: dashboard 1.0.2303, ServerTasks-12392133: Smoke failed on purpose, Revert deployable put
# 1.0.2240 back, Verify revert passed, Revert pin restored environments/tdd/versions.json).
locals {
  static_rollback_environments = [for e in octopusdeploy_environment.this : e.id]
}

# Static deployables (pipeline standard D6 + D8): after "Verify deployable", the read-only smoke test of the site
# (scripts/smoke-staticwebapp.ps1): home page, version.json equal to the release, build-facts.json, topology.json. On
# tdd only, environments/tdd/drill.json can make it fail on purpose (rollback drill).
resource "octopusdeploy_process_step" "smoke_staticwebapp" {
  for_each = local.static_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Smoke"
  type           = "Octopus.AzurePowerShell"
  worker_pool_id = local.worker_pool_id
  container      = local.container
  environments   = local.static_rollback_environments

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/smoke-staticwebapp.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# Static deployables (D10): on failure only, before "Revert pin", deploy the previous version's site again: its build's
# artifact, fetched with the step's GitHub App token (scripts/revert-staticwebapp.ps1), deployed by the same script as
# "Update deployable". Revert pin alone would leave the failed site serving while versions.json names the one before.
resource "octopusdeploy_process_step" "revert_staticwebapp" {
  for_each = local.static_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Revert deployable"
  type           = "Octopus.AzurePowerShell"
  condition      = "Failure"
  worker_pool_id = local.worker_pool_id
  container      = local.container
  environments   = local.static_rollback_environments

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [local.github_token_functions, local.storage_website_functions, file("${path.module}/../scripts/revert-staticwebapp.ps1"), file("${path.module}/../scripts/deploy-staticwebapp.ps1")])
    "OctopusUseBundledTooling"           = "False"
  }
}

# Static deployables: the address Azure assigned to the site goes to environments/<env>/addresses.json on main, in a step of
# its own right after "Smoke" and only when every step before it succeeded, so only an address that was deployed and
# answered is recorded. Like "Record nodes" it receives the GitHub credential (variables.tf, token_steps), has no package
# and runs nothing of an application's: all it reads is the output variable Url of "Update deployable"
# (scripts/record-address.ps1). A record that cannot be written is one warning, not a failed deployment.
resource "octopusdeploy_process_step" "record_address" {
  for_each = local.static_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Record address"
  type           = "Octopus.Script"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [local.github_token_functions, file("${path.module}/../scripts/record-address.ps1")])
    "OctopusUseBundledTooling"           = "False"
  }
}

# Static deployables: right after "Revert deployable", on failure only (decision 0018 slug verify-revert): the smoke
# test again, expecting the previous version (scripts/smoke-staticwebapp.ps1 in its "Verify revert" mode).
resource "octopusdeploy_process_step" "verify_static_revert" {
  for_each = local.static_deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Verify revert"
  type           = "Octopus.AzurePowerShell"
  condition      = "Failure"
  worker_pool_id = local.worker_pool_id
  container      = local.container
  environments   = local.static_rollback_environments

  execution_properties = {
    "Octopus.Action.Azure.AccountId"     = "#{Azure.Account}"
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/../scripts/smoke-staticwebapp.ps1")
    "OctopusUseBundledTooling"           = "False"
  }
}

# Runs only when an earlier step failed: puts the previous version back into versions.json (scripts/revert-pin.ps1).
resource "octopusdeploy_process_step" "revert_pin" {
  for_each = local.deployables

  process_id     = octopusdeploy_process.deployable[each.key].id
  name           = "Revert pin"
  type           = "Octopus.Script"
  condition      = "Failure"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  execution_properties = {
    "Octopus.Action.RunOnServer"         = "true"
    "Octopus.Action.Script.ScriptSource" = "Inline"
    "Octopus.Action.Script.Syntax"       = "PowerShell"
    "Octopus.Action.Script.ScriptBody"   = join("\n", [local.github_token_functions, file("${path.module}/../scripts/revert-pin.ps1")])
    "OctopusUseBundledTooling"           = "False"
  }
}

resource "octopusdeploy_process_steps_order" "deployable" {
  for_each = local.deployables

  process_id = octopusdeploy_process.deployable[each.key].id
  steps = concat(
    [octopusdeploy_process_step.sign_off[each.key].id],
    contains(keys(octopusdeploy_process_step.restore_point), each.key) ? [octopusdeploy_process_step.restore_point[each.key].id] : [],
    [octopusdeploy_process_step.pin[each.key].id],
    contains(keys(local.migrated_deployables), each.key) ? [octopusdeploy_process_step.migrate[each.key].id] : [],
    contains(keys(local.tested_deployables), each.key) ? [octopusdeploy_process_step.prepare_tests[each.key].id] : [],
    contains(keys(local.seeded_deployables), each.key) ? [octopusdeploy_process_step.seed_demo_employees[each.key].id] : [],
    contains(keys(local.schema_deployables), each.key) ? [octopusdeploy_process_step.record_schema[each.key].id] : [],
    contains(keys(local.container_deployables), each.key) ? [octopusdeploy_process_step.update[each.key].id] : [],
    contains(keys(local.static_deployables), each.key) ? [octopusdeploy_process_step.deploy_staticwebapp[each.key].id] : [],
    contains(keys(local.storage_deployables), each.key) ? [octopusdeploy_process_step.deploy_storagewebsite[each.key].id] : [],
    contains(keys(local.own_deployables), each.key) ? [
      octopusdeploy_process_step.deploy_own[each.key].id,
      octopusdeploy_process_step.verify_own[each.key].id,
      octopusdeploy_process_step.record_nodes[each.key].id,
    ] : [octopusdeploy_process_step.verify[each.key].id],
    contains(keys(local.static_deployables), each.key) ? [
      octopusdeploy_process_step.smoke_staticwebapp[each.key].id,
      octopusdeploy_process_step.record_address[each.key].id,
    ] : [],
    # Before the rollback, so a failed acceptance test triggers it. "Close test database" still runs after a failed
    # test (its condition is the variable set when the database was opened). The rollback steps run on failure of any
    # earlier step, including one before the tests.
    contains(keys(local.tested_deployables), each.key) ? [
      octopusdeploy_process_step.open_test_database[each.key].id,
      octopusdeploy_process_step.acceptance_tests[each.key].id,
      octopusdeploy_process_step.close_test_database[each.key].id,
    ] : [],
    # On failure, in this order: the environment is put back first (container image or hosting "own"), then asked
    # ("Verify revert"), then the records are written (nodes for hosting "own", then the pin). None of these steps
    # reads versions.json: each takes the version before from "Pin version". A deployable without acceptance tests
    # keeps this rollback immediately after verify.
    contains(keys(local.container_deployables), each.key) ? [
      octopusdeploy_process_step.revert_container[each.key].id,
      octopusdeploy_process_step.verify_container_revert[each.key].id,
    ] : [],
    contains(keys(local.own_deployables), each.key) ? [
      octopusdeploy_process_step.revert_own[each.key].id,
      octopusdeploy_process_step.verify_revert[each.key].id,
      octopusdeploy_process_step.record_reverted_nodes[each.key].id,
    ] : [],
    contains(keys(local.static_deployables), each.key) ? [
      octopusdeploy_process_step.revert_staticwebapp[each.key].id,
      octopusdeploy_process_step.verify_static_revert[each.key].id,
    ] : [],
    [octopusdeploy_process_step.revert_pin[each.key].id],
  )
}

# ---------------------------------------------------------------- deployment freezes

# One freeze per project and entry of system.json "freezes"; while it runs, Octopus refuses deployments to its
# environments (prod tier unless the entry lists others).
resource "octopusdeploy_project_deployment_freeze" "this" {
  for_each = {
    for pair in setproduct(keys(local.project_ids), range(length(local.freezes))) :
    "${pair[0]}-${local.freezes[pair[1]].name}" => { project = pair[0], freeze = local.freezes[pair[1]] }
  }

  owner_id        = local.project_ids[each.value.project]
  name            = each.value.freeze.name
  start           = each.value.freeze.start
  end             = each.value.freeze.end
  environment_ids = [for name in try(each.value.freeze.environments, local.prod_environments) : octopusdeploy_environment.this[name].id]
}
