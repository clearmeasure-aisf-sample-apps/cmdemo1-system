# The DevOps Digital Twin (clearmeasure-aisf-sample-apps/cmdemo1-digitaltwin), pipeline standard step 10: its Octopus
# project and process belong to this module, like every other deployable's, on the system's lifecycle (tdd automatic,
# uat, staging and prod promoted; the twin goes through staging like the others, owner Dec 9 2026). It is not a system.json deployable: it runs its own Container Apps and database (none of
# infra/), so nothing else of this module or of infra/ is made for it.
#
# Owned elsewhere, on purpose: the project's variables (Azure.*, Twin.*; sensitive ones included) stay in the twin's
# deploy/octopus/terraform, which no longer manages the project or the process (its removed blocks, Nov 29 2026). No
# secret of the twin passes through this module or its state.
#
# Process: the twin's own steps (preflight, deploy, hooks, verify; octopus/twin/*.sh call the scripts packaged in the
# release, package cmdemo1-digitaltwin), the standard "Sign-off" (every environment but the first, so auto-promote
# can promote it), and D10: on failure only, "Revert twin" (the release of the last successful deployment to the
# environment, Octopus.Release.CurrentForEnvironment.Number) then "Verify revert" (the health gate on it). The failed
# deployment stays Failed, so the deployments monitor and auto-promote report it.

# Adopted, not recreated (Nov 29 2026): the project, its process, its four steps and their order as the twin's
# Terraform made them; the twin's deploy/octopus/terraform forgets them (removed blocks, destroy = false).
import {
  to = octopusdeploy_project.twin
  id = "Projects-1121"
}

import {
  to = octopusdeploy_process.twin
  id = "deploymentprocess-Projects-1121"
}

import {
  for_each = {
    preflight = "6e5bfeca-b8b5-41d6-a12c-2c1dba967d30"
    deploy    = "6c184bbc-add8-410c-984a-c5934b6fe433"
    hooks     = "80bd3fdc-5de0-4c36-94f0-0caf78348961"
    verify    = "2a8bc0dc-e33e-4e03-84a7-9f2890ee4827"
  }
  to = octopusdeploy_process_step.twin[each.key]
  id = "deploymentprocess-Projects-1121:${each.value}"
}

import {
  to = octopusdeploy_process_steps_order.twin
  id = "deploymentprocess-Projects-1121"
}

locals {
  twin_package_id   = "${local.slug}-digitaltwin"
  twin_rollout_name = "prod"
  twin_steps = {
    preflight = {
      name      = "Preflight release candidate"
      notes     = "Gate: the image is in the registry and a Bicep what-if of this release for this environment's twin deletes nothing."
      script    = "preflight.sh"
      condition = "Success"
      envs      = []
    }
    deploy = {
      name      = "Deploy twin"
      notes     = "Deploys this environment's twin: waits out a running rebuild, deploys infra/main.json (compiled Bicep) with this release's image, waits for the revision to serve the release number."
      script    = "deploy.sh"
      condition = "Success"
      envs      = []
    }
    hooks = {
      name      = "Register hooks and subscriptions"
      notes     = "Idempotent: GitHub repository webhooks (quota-guarded), the Octopus subscription and Azure Event Grid. Rollout environment only."
      script    = "register-hooks.sh"
      condition = "Success"
      envs      = [octopusdeploy_environment.this[local.twin_rollout_name].id]
    }
    verify = {
      name      = "Verify twin"
      notes     = "Health gate: serving the release, intake and MCP answering (capacity alarms warn only). The non-prod twins (tdd, uat, staging) also run the replay checks."
      script    = "verify.sh"
      condition = "Success"
      envs      = []
    }
    revert = {
      name      = "Revert twin"
      notes     = "D10, on failure only: deploys the release of the environment's last successful deployment again (its image), with the packaged deploy-twin.sh."
      script    = "revert.sh"
      condition = "Failure"
      envs      = []
    }
    verify_revert = {
      name      = "Verify revert"
      notes     = "D10, on failure only, right after Revert twin: the health gate against the release put back."
      script    = "verify-revert.sh"
      condition = "Failure"
      envs      = []
    }
  }
  twin_step_order = ["preflight", "deploy", "hooks", "verify", "revert", "verify_revert"]
}

resource "octopusdeploy_project" "twin" {
  name                                 = "${local.slug}-digitaltwin"
  description                          = "DevOps Digital Twin from ${local.system.system.githubOrg}/${local.slug}-digitaltwin: sign-off, preflight, deploy, hooks (prod), verify; on failure revert to the last successful release and verify it. Managed by ${local.repository} octopus/twin.tf; its variables by the twin's deploy/octopus/terraform."
  project_group_id                     = octopusdeploy_project_group.system.id
  lifecycle_id                         = octopusdeploy_lifecycle.system.id
  tenanted_deployment_participation    = "Untenanted"
  default_guided_failure_mode          = "Off"
  is_disabled                          = false
  is_discrete_channel_release          = false
  default_to_skip_if_already_installed = false

  connectivity_policy {
    allow_deployments_to_no_targets = true
    skip_machine_behavior           = "None"
  }
}

# The project's deployment process exists with the project: creating this resource adopts it (provider 1.20.0).
resource "octopusdeploy_process" "twin" {
  project_id = octopusdeploy_project.twin.id
}

resource "octopusdeploy_process_step" "twin_sign_off" {
  process_id            = octopusdeploy_process.twin.id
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

resource "octopusdeploy_process_step" "twin" {
  for_each = local.twin_steps

  process_id     = octopusdeploy_process.twin.id
  name           = each.value.name
  notes          = each.value.notes
  type           = "Octopus.Script"
  environments   = each.value.envs
  condition      = each.value.condition
  start_trigger  = "StartAfterPrevious"
  worker_pool_id = local.worker_pool_id
  container      = local.container

  packages = {
    twin = {
      package_id           = local.twin_package_id
      feed_id              = local.built_in_feed_id
      acquisition_location = "ExecutionTarget"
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
    "Octopus.Action.Script.Syntax"       = "Bash"
    "Octopus.Action.Script.ScriptBody"   = file("${path.module}/twin/${each.value.script}")
  }
}

resource "octopusdeploy_process_steps_order" "twin" {
  process_id = octopusdeploy_process.twin.id
  steps = concat(
    [octopusdeploy_process_step.twin_sign_off.id],
    [for k in local.twin_step_order : octopusdeploy_process_step.twin[k].id],
  )
}
