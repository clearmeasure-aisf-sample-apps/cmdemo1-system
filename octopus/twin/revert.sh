# D10 (pipeline standard): runs only when an earlier step failed. Deploys this environment's twin again with the release
# of its last successful deployment (Octopus.Release.CurrentForEnvironment.Number): that release's image, through the
# same packaged deploy-twin.sh as "Deploy twin". Output Reverted: the version put back, or empty when there was none.
set -euo pipefail
command -v jq >/dev/null || { curl -fsSL -o /tmp/jq https://github.com/jqlang/jq/releases/download/jq-1.7.1/jq-linux-amd64 && chmod +x /tmp/jq && export PATH="/tmp:$PATH"; }
PREVIOUS=$(get_octopusvariable "Octopus.Release.CurrentForEnvironment.Number")
FAILED=$(get_octopusvariable "Octopus.Release.Number")
set_octopusvariable "Reverted" ""
if [ -z "$PREVIOUS" ] || [ "$PREVIOUS" = "$FAILED" ]; then
  echo "No earlier successful release of the twin in $(get_octopusvariable "Octopus.Environment.Name"): nothing to revert to." >&2
  exit 1
fi
echo "== Reverting the twin from ${FAILED} to ${PREVIOUS}"
PKG=$(get_octopusvariable "Octopus.Action.Package[twin].ExtractedPath")
export ARM_CLIENT_ID=$(get_octopusvariable "Azure.ClientId")
export ARM_CLIENT_SECRET=$(get_octopusvariable "Azure.ClientSecret")
export ARM_TENANT_ID=$(get_octopusvariable "Azure.TenantId")
export ARM_SUBSCRIPTION_ID=$(get_octopusvariable "Azure.SubscriptionId")
export OCTOPUS_URL=$(get_octopusvariable "Twin.OctopusUrl")
export OCTOPUS_API_KEY=$(get_octopusvariable "Twin.OctopusApiKey")
export GH_PAT=$(get_octopusvariable "Twin.GitHubPat")
export WEBHOOK_SECRET=$(get_octopusvariable "Twin.WebhookSecret")
export TWIN_API_KEY=$(get_octopusvariable "Twin.ApiKey")
export TWIN_RESOURCE_GROUP=$(get_octopusvariable "Twin.ResourceGroup")
export TWIN_APP_NAME=$(get_octopusvariable "Twin.AppName")
export TWIN_ENVIRONMENT=$(get_octopusvariable "Octopus.Environment.Name")
export ACR_NAME=$(get_octopusvariable "Twin.AcrName")
IMAGE_OF_RELEASE=$(get_octopusvariable "Twin.Image")
export IMAGE="${IMAGE_OF_RELEASE%:*}:${PREVIOUS}"
export VERSION="$PREVIOUS"
export TWIN_SYSTEM_SLUG=$(get_octopusvariable "Twin.SystemSlug")
export TWIN_INTAKE_TRANSPORT=$(get_octopusvariable "Twin.IntakeTransport")
PLATFORM_FILE=$(get_octopusvariable "Twin.PlatformFile")
if [ -n "$PLATFORM_FILE" ]; then export TWIN_PLATFORM_FILE="$PKG/$PLATFORM_FILE"; fi
export TWIN_OUTPUT_FILE=$(mktemp)
bash "$PKG/deploy/scripts/azure-login.sh"
bash "$PKG/deploy/scripts/deploy-twin.sh"
set_octopusvariable "TwinUrl" "$(cat "$TWIN_OUTPUT_FILE")"
set_octopusvariable "Reverted" "$PREVIOUS"
echo "Reverted the twin to ${PREVIOUS}"
