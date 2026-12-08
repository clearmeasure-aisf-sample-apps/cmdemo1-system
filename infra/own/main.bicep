// Catalog entry "blob-store": a private blob container for one container deployable, which reads and writes it as its
// own identity (no key, no connection string). Copy this file over the system's infra/own/main.bicep, or take its
// resources into the file the system already has there; from then on it is the system's file (README.md beside this
// file: what it costs, its limits, and the checks that go with it).
//
// Issue #542 (2026-11-10): aisf, fworker, fwrunner, Foundry aif-cmdemo1-*, the fworker SQL database, and the factory
// incident alerts/action groups left this template. Deployment stacks apply with --action-on-unmanage deleteResources,
// so the next system deploy in each environment deletes those unmanaged resources. ui, dashboard, scorecard and the
// prod space-scorecard site stay.
targetScope = 'resourceGroup'

@description('The environment this runs in, from ../main.bicep: the system\'s slug, the environment\'s name, the system\'s region, the tags of every resource, and the identity of each container deployable that has one of its own (one that declares secrets in system.json): its name, and the principal ID, client ID and resource ID of id-<slug>-<env>-<deployable>.')
param stack {
  slug: string
  environmentName: string
  location: string
  tags: object
  identities: {
    deployable: string
    principalId: string
    clientId: string
    resourceId: string
  }[]
}

@description('Name of the Container Apps environment the llama.cpp model server runs in, in this resource group; empty: no model server in this environment (system.json system.llm.environments).')
param llmEnvironmentName string = ''
@description('Name and URI (with its trailing slash) of the environment\'s vault, which holds the generated secret llm-api-key.')
param vaultName string = ''
param vaultUri string = ''

// The system's choices: the deployable that gets the store, the container's name, the names of the two settings the
// app reads, and how many days a deleted or overwritten blob can be brought back.
var deployable = 'scorecard'
var containerName = deployable
var containerUriSetting = 'Scorecard__Storage__ContainerUri'
var clientIdSetting = 'Scorecard__Storage__ManagedIdentityClientId'
var softDeleteDays = 7

// The store exists in the environments in which the deployable exists and has an identity of its own. Since
// scorecard is retired (system.json deployables[].retired, decision 0058; its pages are on GitHub Pages) it has no
// identity anywhere, so hasStore is false and the stack removes the store with its app: what it held was the app's
// raw harvest, which a harvest makes again.
var identity = first(filter(stack.identities, i => i.deployable == deployable)) ?? {
  deployable: ''
  principalId: ''
  clientId: ''
  resourceId: ''
}
var hasStore = !empty(identity.deployable)
// 3 to 24 lower-case letters and digits, unique in Azure: the hash is of the resource group.
var accountName = take(toLower('st${stack.slug}${stack.environmentName}${uniqueString(resourceGroup().id)}'), 24)
// Storage Blob Data Contributor: read, write and delete blobs; no key, no account setting.
var blobDataContributor = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')

resource account 'Microsoft.Storage/storageAccounts@2024-01-01' = if (hasStore) {
  name: accountName
  location: stack.location
  tags: stack.tags
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2024-01-01' = if (hasStore) {
  parent: account
  name: 'default'
  properties: {
    deleteRetentionPolicy: {
      enabled: true
      days: softDeleteDays
    }
    containerDeleteRetentionPolicy: {
      enabled: true
      days: softDeleteDays
    }
  }
}

resource container 'Microsoft.Storage/storageAccounts/blobServices/containers@2024-01-01' = if (hasStore) {
  parent: blobs
  name: containerName
  properties: {
    publicAccess: 'None'
  }
}

// On the container, not the account: the deployable reads and writes its own container and nothing else.
resource access 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (hasStore) {
  scope: container
  name: guid(container.id, deployable, blobDataContributor)
  properties: {
    principalId: identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: blobDataContributor
  }
}

var system = loadJsonContent('../../system.json')

// Space-level scorecard site in prod (design "Space-level scorecard on cmis"): public blob containers of a storage
// account in prod, which the nightly runbook "Refresh space scorecard" of each such space (Octopus project
// <prefix>-scorecard-space of its space, environment prod) writes. cmdemo1's own pages left it for private GitHub
// Pages in step 5 (repository clearmeasure-aisf-sample-apps/cmdemo1-scorecard-site), with them its container
// "scorecard" and the federated credential of <slug>-scorecard-space.
// A public blob container, not a static website: ARM has no static website setting, and under the stack's deny
// settings only the deploy identity could switch it on, which no step of the system's deployment does for a resource
// of infra/own. Anonymous reads of single blobs only: a container cannot be listed.
// The runbooks sign in as an identity of their own (an Octopus Azure OpenID Connect account <prefix>-scorecard-site
// that space-scorecard/setup-octopus.ps1 makes), not as the deploy identity: a runbook runs the code of whatever branch
// a manual run names, so the identity may write the site's containers and nothing else.
var hasScorecardSite = stack.environmentName == 'prod'
var scorecardSiteName = take(toLower('st${stack.slug}${stack.environmentName}ssc${uniqueString(resourceGroup().id)}'), 24)
var scorecardSiteTags = union(stack.tags, { purpose: 'space-scorecard' })
// The demo spaces whose scorecard this site publishes (step 4 of the design): each a container of its own,
// scorecard-<prefix>, which the identity writes for runs of project <prefix>-scorecard-space of that space's prod
// (space-scorecard/<prefix>.json, site.container). Their Azure stacks are their systems'; this site is cmdemo1's.
var scorecardSiteSpaces = loadJsonContent('scorecard-site-spaces.json')

resource scorecardSite 'Microsoft.Storage/storageAccounts@2024-01-01' = if (hasScorecardSite) {
  name: scorecardSiteName
  location: stack.location
  tags: scorecardSiteTags
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    accessTier: 'Hot'
    // Needed for the containers' anonymous reads below; no other container is in this account.
    allowBlobPublicAccess: true
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource scorecardSiteBlobs 'Microsoft.Storage/storageAccounts/blobServices@2024-01-01' = if (hasScorecardSite) {
  parent: scorecardSite
  name: 'default'
}

resource scorecardSiteIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = if (hasScorecardSite) {
  name: 'id-${stack.slug}-${stack.environmentName}-scorecard-site'
  location: stack.location
  tags: scorecardSiteTags
}

// Each space's pages: its own public container, a federated credential for its runbook's runs, the same writer role.
resource scorecardSpacePages 'Microsoft.Storage/storageAccounts/blobServices/containers@2024-01-01' = [for s in scorecardSiteSpaces: if (hasScorecardSite) {
  parent: scorecardSiteBlobs
  name: 'scorecard-${s.prefix}'
  properties: {
    publicAccess: 'Blob'
  }
}]

// One at a time: Azure refuses concurrent writes of federated credentials of one identity.
@batchSize(1)
resource scorecardSpaceOctopus 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = [for s in scorecardSiteSpaces: if (hasScorecardSite) {
  parent: scorecardSiteIdentity
  name: 'octopus-scorecard-space-${s.prefix}'
  properties: {
    issuer: system.octopus.url
    subject: 'space:${s.spaceSlug}:project:${s.prefix}-scorecard-space:environment:${stack.environmentName}'
    audiences: [
      'api://AzureADTokenExchange'
    ]
  }
}]

resource scorecardSpaceWriter 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (s, i) in scorecardSiteSpaces: if (hasScorecardSite) {
  scope: scorecardSpacePages[i]
  name: guid(scorecardSpacePages[i].id, 'scorecard-site', blobDataContributor)
  properties: {
    principalId: scorecardSiteIdentity!.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: blobDataContributor
  }
}]

// ---------------------------------------------------------------------------------------------------------------------
// llama.cpp model server (decisions of Jeffrey, Dec 7 2026): the official llama.cpp server image, CPU only on the
// Consumption profile, scale to zero, one replica at most. Since cmdemo1-workorders #2317 it serves the work-order
// intake parser: Gemma 3 270M, fully fine-tuned by Clear Measure for intake JSON (Q8_0 GGUF, 292 MB; a Model
// Derivative of google/gemma-3-270m-it under the Gemma Terms of Use, ai.google.dev/gemma/terms). The model is not
// public: it is a layer of an image in the system's private registry (cmdemo1/llm-intake-270m, the pinned llama.cpp
// server image plus /model/workorder-intake-270m-q8_0.gguf with its NOTICE and README), which the server pulls as its
// own identity (AcrPull on the registry), so no secret is involved. The address is public but every call except
// /health needs the API key (llama-server --api-key, read from LLAMA_API_KEY), a secret of the vault that the app reads
// by reference as that identity.
// The Azure Files share and its environment storage 'models-rw' of the Gemma 4 E2B server (#1500-#1505) stay as they
// are, no longer mounted: retiring them is a decision of its own.
// Cost (retail, South Central US): nothing at zero replicas; about $0.22 an hour while active (2 vCPU, 4 GiB), plus
// the share (pennies: Standard LRS).
// ---------------------------------------------------------------------------------------------------------------------
var hasLlm = !empty(llmEnvironmentName) && stack.environmentName == 'tdd'
var llmConsumers = union({ llm: {} }, system.system).llm.?consumers ?? []
var llmShareName = 'models'
// The environment's storage that mounts the share. Its access mode cannot be updated in place (Azure refuses), so the
// read-write mount has a name of its own; the read-only 'models' of the first apply is removed with this apply.
var llmMountName = 'models-rw'
var llmAccountName = take(toLower('stllm${stack.slug}${uniqueString(resourceGroup().id)}'), 24)
// The intake parser image, by digest (tag 1.0.0, write- and delete-locked in the registry): the "server" image of
// ghcr.io/ggml-org/llama.cpp for linux/amd64 on Dec 7 2026 (sha256:3edeb449...) plus the model layer.
var llmImage = '${system.azure.registry.loginServer}/${stack.slug}/llm-intake-270m@sha256:7bf3b698510ad1286fc332c666b52c2e8941c81fb83ad7aede69e962a3c917ed'
var llmModelPath = '/model/workorder-intake-270m-q8_0.gguf'
var acrPull = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')
var keyVaultSecretsUser = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')

resource llmAccount 'Microsoft.Storage/storageAccounts@2024-01-01' = if (hasLlm) {
  name: llmAccountName
  location: stack.location
  tags: stack.tags
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    // Container Apps mounts an Azure Files share with the account key only.
    allowSharedKeyAccess: true
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource llmFiles 'Microsoft.Storage/storageAccounts/fileServices@2024-01-01' = if (hasLlm) {
  parent: llmAccount
  name: 'default'
}

resource llmShare 'Microsoft.Storage/storageAccounts/fileServices/shares@2024-01-01' = if (hasLlm) {
  parent: llmFiles
  name: llmShareName
  properties: {
    shareQuota: 10
    enabledProtocols: 'SMB'
  }
}

resource llmEnvironment 'Microsoft.App/managedEnvironments@2024-03-01' existing = if (hasLlm) {
  name: llmEnvironmentName
}

resource llmMount 'Microsoft.App/managedEnvironments/storages@2024-03-01' = if (hasLlm) {
  parent: llmEnvironment
  name: llmMountName
  properties: {
    azureFile: {
      accountName: llmAccountName
      accountKey: llmAccount!.listKeys().keys[0].value
      shareName: llmShareName
      accessMode: 'ReadWrite'
    }
  }
  dependsOn: [
    llmShare
  ]
}

resource llmIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = if (hasLlm) {
  name: 'id-${stack.slug}-${stack.environmentName}-llm'
  location: stack.location
  tags: stack.tags
}

resource llmVault 'Microsoft.KeyVault/vaults@2023-07-01' existing = if (hasLlm) {
  name: vaultName
}

resource llmKeySecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = if (hasLlm) {
  parent: llmVault
  name: 'llm-api-key'
}

// On the secret, not the vault: the model server reads its API key and nothing else.
resource llmKeyReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (hasLlm) {
  scope: llmKeySecret
  name: guid(llmKeySecret.id, 'llm', keyVaultSecretsUser)
  properties: {
    principalId: llmIdentity!.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: keyVaultSecretsUser
  }
}

resource llmRegistry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = if (hasLlm) {
  name: system.azure.registry.name
}

// The model server pulls its image (and with it the model) from the system's registry as its own identity.
resource llmImagePuller 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (hasLlm) {
  scope: llmRegistry
  name: guid(llmRegistry.id, 'llm', acrPull)
  properties: {
    principalId: llmIdentity!.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: acrPull
    description: 'id-${stack.slug}-${stack.environmentName}-llm: pull the intake parser image'
  }
}

resource llmApp 'Microsoft.App/containerApps@2024-03-01' = if (hasLlm) {
  name: 'ca-${stack.slug}-${stack.environmentName}-llm'
  location: stack.location
  tags: stack.tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${llmIdentity.id}': {}
    }
  }
  properties: {
    environmentId: llmEnvironment.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8080
        transport: 'http'
        allowInsecure: false
      }
      registries: [
        {
          server: system.azure.registry.loginServer
          identity: llmIdentity.id
        }
      ]
      secrets: [
        {
          name: 'llm-api-key'
          // Versionless: a rotated value is picked up without a new revision.
          keyVaultUrl: '${vaultUri}secrets/llm-api-key'
          identity: llmIdentity.id
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'llama'
          image: llmImage
          args: [
            '-m'
            llmModelPath
            '-a'
            'workorder-intake-270m'
            '-t'
            '2'
            // One intake request is about 550 tokens (the rules prompt, the request and the JSON reply).
            '-c'
            '2048'
            '-np'
            '1'
            // A full-size cache for Gemma's sliding-window layers: without it the shared system prompt is not reused
            // between requests (cache_prompt), with it a parse skips most of its prompt processing.
            '--swa-full'
            '--host'
            '0.0.0.0'
            '--port'
            '8080'
          ]
          env: [
            {
              name: 'LLAMA_API_KEY'
              secretRef: 'llm-api-key'
            }
          ]
          resources: {
            cpu: json('2')
            memory: '4Gi'
          }
          probes: [
            {
              // /health needs no key. It answers 503 until the model is loaded.
              type: 'Startup'
              httpGet: {
                path: '/health'
                port: 8080
              }
              initialDelaySeconds: 5
              periodSeconds: 5
              failureThreshold: 60
            }
          ]
        }
      ]
      scale: {
        minReplicas: 0
        maxReplicas: 1
        rules: [
          {
            name: 'http'
            http: {
              metadata: {
                concurrentRequests: '4'
              }
            }
          }
        ]
      }
    }
  }
  dependsOn: [
    llmKeyReader
    llmImagePuller
  ]
}

output llmAppFqdn string = hasLlm ? llmApp!.properties.configuration.ingress.fqdn : ''
output llmStorageAccount string = hasLlm ? llmAccountName : ''

@description('Settings for container deployables, by deployable and then by name: { "<deployable>": { "<NAME>": "<value>" } }. Each becomes an environment variable of that deployable\'s container app. Never a secret: a value here is readable in the deployment.')
output settings object = union(
  hasStore
    ? {
        '${deployable}': {
          '${containerUriSetting}': '${account!.properties.primaryEndpoints.blob}${containerName}'
          '${clientIdSetting}': identity.clientId
        }
      }
    : {},
  // system.llm.consumers: each gets the model server's address (its key comes by a vault reference, main.bicep).
  hasLlm ? toObject(llmConsumers, c => c.deployable, c => { '${c.urlEnv}': 'https://${llmApp!.properties.configuration.ingress.fqdn}' }) : {}
)
