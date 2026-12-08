// The nonprod group of the seed: the shared registry, the Terraform state account of octopus/, the identities of the
// GitHub workflows (plan, octopus-config, acr-push), and the nonprod tier (seed-tier.bicep). With containerRegistry
// false (a system whose apps are no container images) there is no registry, and nothing that exists for it: no
// acr-push identity, no ACR role and no ACR role assignment.
targetScope = 'resourceGroup'

param slug string
param location string
param tags object
param githubIssuer string
param octopusIssuer string
param audience string
param planSubject string
param octopusConfigSubject string

@description('GitHub OIDC subject of the nightly capability checks of the system repository (environment "capabilities"); they sign in as the plan identity.')
param capabilitiesSubject string

@description('False for a system that needs no container registry: the registry, the acr-push identity and every ACR role and role assignment are left out, and the outputs registry and acrPush are {}.')
param containerRegistry bool
param acrPushSubjects array

@description('Named release subjects of the acr-push identity, credential name suffix to OIDC subject: each becomes federated credential github-release-<name> (pipeline standard step 9: {"twin": "<cmdemo1-digitaltwin subject>"}). Unlike acrPushSubjects, whose credentials are numbered by position, a name stays put when the list changes.')
param acrPushNamedSubjects object = {}

@description('Default-branch subjects of the acr-push identity: github-default-branch-<name>, subject <prefix>:ref:refs/heads/master.')
param acrPushDefaultBranchSubjects object = {}

@description('When set, a second federated credential on the octopus-config identity trusts this GitHub subject (environment deploy-identity-seed).')
param deployIdentitySeedSubject string = ''

@description('GitHub OIDC subjects allowed to sign in as the nonprod deploy identity (Owner of this resource group).')
param githubDeployNonprodSubjects array = []

param deploySubjects array
param appEnvironments array

@description('Names of every environment of the system, of both tiers: those the resources of this module serve (the registry, the Terraform state, the plan, octopus-config and acr-push identities).')
param servedEnvironments array = []

@description('GitHub OIDC subject of the pool-manager workflow (environment "pool-manager"); it signs in as the pool app identity.')
param poolManagerSubject string = ''

@description('True when the pool lease store (blob storage for slot-N leases) is created here; the pool stack then references it.')
param poolLeaseStore bool = false

// What every environment shares is tagged with the list of them ("tdd,uat,prod"): the runtime diagram draws it in
// each, and the cost report counts it as shared (decisions 0037 and 0039).
var sharedTags = empty(servedEnvironments) ? tags : union(tags, { environment: join(servedEnvironments, ',') })

var suffix = take(uniqueString(resourceGroup().id, slug), 6)

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' = if (containerRegistry) {
  name: 'acr${slug}${suffix}'
  location: location
  // The environments that pull from it, as a list: the runtime diagram draws it in each of them.
  tags: sharedTags
  sku: {
    name: 'Basic'
  }
  properties: {
    adminUserEnabled: false
  }
}

resource state 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: 'st${slug}tf${suffix}'
  location: location
  tags: sharedTags
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: state
  name: 'default'
}

resource stateContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobs
  name: 'tfstate'
}

// The plan identity: what-if previews of pull requests, the nightly drift check (Reader) and the cost the health
// dashboard shows (Cost Management Reader).
resource plan 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${slug}-plan'
  location: location
  tags: sharedTags
}

resource planCredential 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = {
  parent: plan
  name: 'github-azure-read'
  properties: {
    issuer: githubIssuer
    subject: planSubject
    audiences: [audience]
  }
}

resource planCapabilitiesCredential 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = {
  parent: plan
  name: 'github-capabilities'
  properties: {
    issuer: githubIssuer
    subject: capabilitiesSubject
    audiences: [audience]
  }
  dependsOn: [planCredential]
}

module planReader 'role-assignment.bicep' = {
  name: 'seed-${slug}-nonprod-reader'
  params: {
    principalId: plan.properties.principalId
    roleDefinitionId: 'acdd72a7-3385-48ef-bd42-f606fba81ae7' // Reader
    description: 'id-${slug}-plan: what-if previews and drift checks of nonprod'
  }
}

// What the environments cost, for the health dashboard (workflow "delivery", scripts/write-cost.ps1): the plan identity
// asks Cost Management at the scope of each of the system's groups, so the role is assigned per group, never on the
// subscription.
module planCostReader 'role-assignment.bicep' = {
  name: 'seed-${slug}-nonprod-cost-reader'
  params: {
    principalId: plan.properties.principalId
    roleDefinitionId: '72fafb9e-0641-4937-9268-a91bfd8191a3' // Cost Management Reader
    description: 'id-${slug}-plan: the cost of nonprod, for the health dashboard'
  }
}

// The pool app identity: used by every pool slot Container App, the lease workflow, and the pool manager.
// Federated credential for the pool-manager GitHub Actions workflow (issue #652).
resource poolApp 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${slug}-pool-app'
  location: location
  tags: sharedTags
}

resource poolAppCredential 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = if (!empty(poolManagerSubject)) {
  parent: poolApp
  name: 'github-pool-manager'
  properties: {
    issuer: githubIssuer
    subject: poolManagerSubject
    audiences: [audience]
  }
}

// The pool lease store: Azure blob storage for slot-N leases. Containers are slot-1 .. slot-N (mapped from pool-N).
// The pool app identity gets Storage Blob Data Contributor on the leases container.
resource leaseStore 'Microsoft.Storage/storageAccounts@2023-05-01' = if (poolLeaseStore) {
  name: 'st${slug}pool${suffix}'
  location: location
  tags: union(sharedTags, { purpose: 'pool-lease-store' })
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource leaseBlobs 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = if (poolLeaseStore) {
  parent: leaseStore
  name: 'default'
}

resource leaseContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = if (poolLeaseStore) {
  parent: leaseBlobs
  name: 'leases'
}

resource leaseStoreContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (poolLeaseStore) {
  name: guid(leaseStore.id, poolApp.id, 'blob-contributor')
  scope: leaseStore
  properties: {
    principalId: poolApp.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
    description: 'id-${slug}-pool-app: Storage Blob Data Contributor on the lease store (slot-N leases)'
  }
}

// The octopus-config identity: the Terraform state of octopus/ only (Storage Blob Data Contributor on the account).
resource octopusConfig 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${slug}-octopus-config'
  location: location
  tags: sharedTags
}

resource octopusConfigCredential 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = {
  parent: octopusConfig
  name: 'github-octopus'
  properties: {
    issuer: githubIssuer
    subject: octopusConfigSubject
    audiences: [audience]
  }
}

resource octopusConfigDeployIdentitySeedCredential 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = if (!empty(deployIdentitySeedSubject)) {
  parent: octopusConfig
  name: 'github-deploy-identity-seed'
  properties: {
    issuer: githubIssuer
    subject: deployIdentitySeedSubject
    audiences: [audience]
  }
  dependsOn: [octopusConfigCredential]
}

resource stateWriter 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(state.id, octopusConfig.id, 'blob-data-contributor')
  scope: state
  properties: {
    principalId: octopusConfig.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
    description: 'id-${slug}-octopus-config: Terraform state of octopus/'
  }
}

// The acr-push identity: the release workflows of the app repositories push images (AcrPush on the registry).
resource acrPush 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = if (containerRegistry) {
  name: 'id-${slug}-acr-push'
  location: location
  tags: sharedTags
}

@batchSize(1)
resource acrPushCredentials 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = [
  for (subject, i) in acrPushSubjects: if (containerRegistry) {
    parent: acrPush
    name: 'github-release-${i}'
    properties: {
      issuer: githubIssuer
      subject: subject
      audiences: [audience]
    }
  }
]

@batchSize(1)
resource acrPushNamedCredentials 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = [
  for item in items(acrPushNamedSubjects): if (containerRegistry) {
    parent: acrPush
    name: 'github-release-${item.key}'
    properties: {
      issuer: githubIssuer
      subject: item.value
      audiences: [audience]
    }
    dependsOn: [acrPushCredentials]
  }
]

@batchSize(1)
resource acrPushDefaultBranchCredentials 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = [
  for item in items(acrPushDefaultBranchSubjects): if (containerRegistry) {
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

resource acrPusher 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (containerRegistry) {
  name: guid(registry.id, acrPush.id, 'acrpush')
  scope: registry
  properties: {
    principalId: acrPush!.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '8311e382-0749-4cb8-b61a-304f252e45ec')
    description: 'id-${slug}-acr-push: release workflows of the app repositories'
  }
}

// Released images are write-locked by the release workflow (az acr repository update --write-enabled false), which
// AcrPush does not allow: this role adds only the repository metadata rights, on this registry.
resource tagLockRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (containerRegistry) {
  name: guid(registry.id, 'acr-tag-lock')
  properties: {
    roleName: 'ACR tag lock (${slug})'
    description: 'Lock released image tags of the ${slug} registry (repository metadata read and write).'
    type: 'CustomRole'
    permissions: [
      {
        // Registry permission mode "legacy" (the default): repository metadata rights are control-plane actions.
        actions: [
          'Microsoft.ContainerRegistry/registries/metadata/read'
          'Microsoft.ContainerRegistry/registries/metadata/write'
        ]
        notActions: []
      }
    ]
    assignableScopes: [
      registry.id
    ]
  }
}

resource tagLocker 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (containerRegistry) {
  name: guid(registry.id, acrPush.id, 'acr-tag-lock')
  scope: registry
  properties: {
    principalId: acrPush!.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: tagLockRole.id
    description: 'id-${slug}-acr-push: write-lock released image tags'
  }
}

// The capability checks read the lock state of released images. In permission mode "legacy" the registry hands out a
// data-plane token only to an identity with pull rights, so metadata read alone fails the token exchange ("Unable to
// authenticate using AAD"); both are read-only.
resource registryMetadataReadRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (containerRegistry) {
  name: guid(registry.id, 'acr-metadata-read')
  properties: {
    roleName: 'ACR metadata read (${slug})'
    description: 'Read images and repository metadata of the ${slug} registry, such as the lock state of released images.'
    type: 'CustomRole'
    permissions: [
      {
        actions: [
          'Microsoft.ContainerRegistry/registries/pull/read'
          'Microsoft.ContainerRegistry/registries/metadata/read'
        ]
        notActions: []
      }
    ]
    assignableScopes: [
      registry.id
    ]
  }
}

resource planMetadataReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (containerRegistry) {
  name: guid(registry.id, plan.id, 'acr-metadata-read')
  scope: registry
  properties: {
    principalId: plan.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: registryMetadataReadRole.id
    description: 'id-${slug}-plan: lock state of released images (capability checks)'
  }
}

module tier 'seed-tier.bicep' = {
  name: 'seed-${slug}-nonprod-tier'
  params: {
    slug: slug
    tier: 'nonprod'
    location: location
    tags: tags
    githubIssuer: githubIssuer
    octopusIssuer: octopusIssuer
    audience: audience
    deploySubjects: deploySubjects
    githubDeployOidcSubjects: githubDeployNonprodSubjects
    appEnvironments: appEnvironments
  }
}

module nonprodAcrPull 'registry-pull.bicep' = if (containerRegistry) {
  name: 'seed-${slug}-nonprod-acr-pull'
  params: {
    registryName: registry.name
    principalIds: map(tier.outputs.apps, a => a.principalId)
  }
}

// Without a registry: {} for registry and for acrPush (seed.bicep then leaves acrPush out of its identities).
output registry object = containerRegistry
  ? {
      name: registry.name
      loginServer: registry!.properties.loginServer
    }
  : {}

output terraformState object = {
  resourceGroup: resourceGroup().name
  storageAccount: state.name
  container: stateContainer.name
}

output plan object = {
  name: plan.name
  clientId: plan.properties.clientId
  principalId: plan.properties.principalId
}

output octopusConfig object = {
  name: octopusConfig.name
  clientId: octopusConfig.properties.clientId
  principalId: octopusConfig.properties.principalId
}

output acrPush object = containerRegistry
  ? {
      name: acrPush.name
      clientId: acrPush!.properties.clientId
      principalId: acrPush!.properties.principalId
    }
  : {}

output deploy object = tier.outputs.deploy
output apps array = tier.outputs.apps

// Pool identity: the identity every pool slot Container App, the lease workflow, and the pool manager use.
output poolApp object = {
  name: poolApp.name
  clientId: poolApp.properties.clientId
  principalId: poolApp.properties.principalId
}

// Pool lease store: the storage account and container for slot-N leases. {} when poolLeaseStore is false.
output leaseStore object = poolLeaseStore
  ? {
      name: leaseStore.name
      blobEndpoint: leaseStore!.properties.primaryEndpoints.blob
      container: leaseContainer.name
    }
  : {}
