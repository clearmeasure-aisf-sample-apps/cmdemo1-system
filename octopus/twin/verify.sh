# Health gate in every environment: this environment's twin must serve this release. tdd and uat (their own twin
# instances, #77) must also pass the replay checks before the release can be promoted.
set -euo pipefail
command -v jq >/dev/null || { curl -fsSL -o /tmp/jq https://github.com/jqlang/jq/releases/download/jq-1.7.1/jq-linux-amd64 && chmod +x /tmp/jq && export PATH="/tmp:$PATH"; }
PKG=$(get_octopusvariable "Octopus.Action.Package[twin].ExtractedPath")
export TWIN_ENVIRONMENT=$(get_octopusvariable "Octopus.Environment.Name")
export TWIN_URL=$(get_octopusvariable "Octopus.Action[Deploy twin].Output.TwinUrl")
if [ -z "$TWIN_URL" ]; then export TWIN_URL=$(get_octopusvariable "Octopus.Action[Preflight release candidate].Output.TwinUrl"); fi
export TWIN_API_KEY=$(get_octopusvariable "Twin.ApiKey")
export WEBHOOK_SECRET=$(get_octopusvariable "Twin.WebhookSecret")
export EXPECTED_VERSION=$(get_octopusvariable "Octopus.Release.Number")
if [ "$TWIN_ENVIRONMENT" != "prod" ]; then
  export ARM_CLIENT_ID=$(get_octopusvariable "Azure.ClientId")
  export ARM_CLIENT_SECRET=$(get_octopusvariable "Azure.ClientSecret")
  export ARM_TENANT_ID=$(get_octopusvariable "Azure.TenantId")
  export ARM_SUBSCRIPTION_ID=$(get_octopusvariable "Azure.SubscriptionId")
  export TWIN_RESOURCE_GROUP=$(get_octopusvariable "Twin.ResourceGroup")
  export TWIN_SYSTEM_SLUG=$(get_octopusvariable "Twin.SystemSlug")
  bash "$PKG/deploy/scripts/azure-login.sh"
  source "$PKG/deploy/scripts/twin-env-secrets.sh"
fi
bash "$PKG/deploy/scripts/verify-twin.sh"
if [ "$TWIN_ENVIRONMENT" != "prod" ]; then
  REPLAY_LABEL="${TWIN_ENVIRONMENT}-${EXPECTED_VERSION}-$(date -u +%H%M%S)" bash "$PKG/deploy/scripts/replay-check.sh"
fi
