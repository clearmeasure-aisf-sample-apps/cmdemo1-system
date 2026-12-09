// GitOps decommission demo (the system's own file, like own/edge.bicep): app2-ui, retired in #512, stands again as a
// Linux web app on a Free (F1) App Service plan in the environments own/app2-ui-demo.json lists (tdd only). It is a
// placeholder: no code is deployed, so the site serves App Service's default page; no identity, no database login, no
// Key Vault secret, no Octopus project, no Front Door origin, and it is no entry of main.bicep's output "deployables",
// so no deployment step, availability probe or verification of the other deployables sees it. The resources are the
// stack's (stack-<slug>-<env>): the pull request that removes this module is what deletes them (--action-on-unmanage
// deleteResources; apply-environment.ps1 deletes the web app first, so the stack can delete the plan).
// Cost: F1 is $0 (60 CPU minutes a day, no Always On).
targetScope = 'resourceGroup'

param slug string
param environmentName string
param location string
param tags object

// The names #512 removed: the tier's plan asp-<slug>-<first environment of the tier> and app-<slug>-<env>-<deployable>.
var planName = 'asp-${slug}-${environmentName}'
var siteName = 'app-${slug}-${environmentName}-app2-ui'

resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: planName
  location: location
  tags: union(tags, { deployable: 'app2-ui' })
  kind: 'linux'
  sku: {
    name: 'F1'
    tier: 'Free'
  }
  properties: {
    reserved: true
  }
}

resource site 'Microsoft.Web/sites@2024-04-01' = {
  name: siteName
  location: location
  tags: union(tags, { deployable: 'app2-ui' })
  kind: 'app,linux'
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    siteConfig: {
      linuxFxVersion: 'DOTNETCORE|10.0'
      alwaysOn: false
      ftpsState: 'Disabled'
      minTlsVersion: '1.2'
      http20Enabled: true
    }
  }
}

output planName string = plan.name
output webApp string = site.name
output url string = 'https://${site.properties.defaultHostName}'
