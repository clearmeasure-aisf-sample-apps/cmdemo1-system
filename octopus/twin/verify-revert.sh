# D10 (pipeline standard): right after "Revert twin", on failure only. The health gate of "Verify twin" (packaged
# verify-twin.sh) against the release put back; no replay checks. Fails when the revert put nothing back.
set -euo pipefail
command -v jq >/dev/null || { curl -fsSL -o /tmp/jq https://github.com/jqlang/jq/releases/download/jq-1.7.1/jq-linux-amd64 && chmod +x /tmp/jq && export PATH="/tmp:$PATH"; }
REVERTED=$(get_octopusvariable "Octopus.Action[Revert twin].Output.Reverted")
if [ -z "$REVERTED" ]; then
  echo "The revert did not put an earlier release back: the twin in $(get_octopusvariable "Octopus.Environment.Name") may still run the failed release." >&2
  exit 1
fi
PKG=$(get_octopusvariable "Octopus.Action.Package[twin].ExtractedPath")
export TWIN_ENVIRONMENT=$(get_octopusvariable "Octopus.Environment.Name")
export TWIN_URL=$(get_octopusvariable "Octopus.Action[Revert twin].Output.TwinUrl")
export TWIN_API_KEY=$(get_octopusvariable "Twin.ApiKey")
export WEBHOOK_SECRET=$(get_octopusvariable "Twin.WebhookSecret")
export EXPECTED_VERSION="$REVERTED"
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
echo "The twin in ${TWIN_ENVIRONMENT} serves ${REVERTED} again and passed the health gate."
