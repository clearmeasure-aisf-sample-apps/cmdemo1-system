// Patches id-<slug>-acr-push federated credentials without a subscription-scoped seed deployment.
// Deploy with az deployment group create into the nonprod resource group while signed in as
// id-<slug>-deploy-nonprod (Owner of the group). Used by deploy-identity-seed when subscription Owner is unavailable.
targetScope = 'resourceGroup'

param slug string
param githubIssuer string
param audience string

@description('Named release subjects: credential github-release-<key>.')
param acrPushNamedSubjects object = {}

@description('Default-branch subjects: credential github-default-branch-<key>.')
param acrPushDefaultBranchSubjects object = {}

resource acrPush 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: 'id-${slug}-acr-push'
}

@batchSize(1)
resource acrPushNamedCredentials 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = [
  for item in items(acrPushNamedSubjects): {
    parent: acrPush
    name: 'github-release-${item.key}'
    properties: {
      issuer: githubIssuer
      subject: item.value
      audiences: [audience]
    }
  }
]

@batchSize(1)
resource acrPushDefaultBranchCredentials 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = [
  for item in items(acrPushDefaultBranchSubjects): {
    parent: acrPush
    name: 'github-default-branch-${item.key}'
    properties: {
      issuer: githubIssuer
      subject: item.value
      audiences: [audience]
    }
    dependsOn: [acrPushNamedCredentials]
  }
]