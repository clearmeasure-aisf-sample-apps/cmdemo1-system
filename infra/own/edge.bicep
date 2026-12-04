// TDD edge defenses (FCOS-21, approved by Jeffrey on Dec 3 2026): Azure Front Door Standard in front of the environment's
// public app, with a web application firewall (WAF) policy of custom rules, and one rate-limit rule per client address.
// The system's file, like own/main.bicep (no template sync changes it). infra/main.bicep calls it after the apps, for
// the environments named in its variable edgeEnvironments, and its resources are resources of that environment's stack.
//
// What it is, and what it is not:
//   - Front Door Standard (about 35 USD a month for the profile) and one WAF policy (about 5 USD plus 1 USD a rule
//     a month, and the request fee). Managed rule sets (Default Rule Set, bot protection) and Azure DDoS Protection
//     are not here: managed rules need the Premium tier (about 330 USD a month), DDoS Protection Standard about
//     3,000 USD a month. Jeffrey did not approve either. Front Door's own network-layer protection is on for every profile.
//   - Rate limit: a client address that sends more than rateLimitPerMinute requests in a minute to this endpoint is
//     answered with HTTP 429 (the policy's custom block status) until the minute has passed, at the edge, before the
//     request reaches the Container App.
//   - A client that knows the app's own address (ca-<slug>-<env>-<deployable>.<domain>) can still reach the app without
//     Front Door: the pipeline, the acceptance tests and the dashboards use that address. Locking the app to Front Door
//     (the X-Azure-FDID header in the app) is a change of the application, not of this template.
targetScope = 'resourceGroup'

param slug string
param environmentName string
param tags object
@description('The deployable whose public app the endpoint serves.')
param deployable string
@description('The app\'s public host name, without a scheme: the one origin.')
param originHostName string
@description('Path Front Door probes on the origin. It must not reach the database.')
param probePath string = '/_healthcheck'
@minValue(10)
@maxValue(5000)
@description('Requests one client address may send to the endpoint in one minute before it is answered with 429.')
param rateLimitPerMinute int = 300

var profileName = 'afd-${slug}-${environmentName}'
var endpointName = '${slug}-${environmentName}-${deployable}'
var wafPolicyName = 'waf${replace(slug, '-', '')}${environmentName}'

resource profile 'Microsoft.Cdn/profiles@2024-02-01' = {
  name: profileName
  location: 'global'
  tags: tags
  sku: {
    name: 'Standard_AzureFrontDoor'
  }
  properties: {
    originResponseTimeoutSeconds: 60
  }
}

resource endpoint 'Microsoft.Cdn/profiles/afdEndpoints@2024-02-01' = {
  parent: profile
  name: endpointName
  location: 'global'
  tags: union(tags, { deployable: deployable })
  properties: {
    enabledState: 'Enabled'
  }
}

resource originGroup 'Microsoft.Cdn/profiles/originGroups@2024-02-01' = {
  parent: profile
  name: endpointName
  properties: {
    loadBalancingSettings: {
      sampleSize: 4
      successfulSamplesRequired: 3
      additionalLatencyInMilliseconds: 50
    }
    healthProbeSettings: {
      probePath: probePath
      probeRequestType: 'GET'
      probeProtocol: 'Https'
      // The probes come from every edge location, all day, and the app scales to zero: the longest interval keeps the
      // probes from holding a replica up that nothing else asks for.
      probeIntervalInSeconds: 255
    }
    sessionAffinityState: 'Disabled'
  }
}

resource origin 'Microsoft.Cdn/profiles/originGroups/origins@2024-02-01' = {
  parent: originGroup
  name: 'app'
  properties: {
    hostName: originHostName
    originHostHeader: originHostName
    httpPort: 80
    httpsPort: 443
    priority: 1
    weight: 1000
    enabledState: 'Enabled'
    enforceCertificateNameCheck: true
  }
}

resource route 'Microsoft.Cdn/profiles/afdEndpoints/routes@2024-02-01' = {
  parent: endpoint
  name: 'all'
  dependsOn: [
    origin
  ]
  properties: {
    originGroup: {
      id: originGroup.id
    }
    supportedProtocols: [
      'Http'
      'Https'
    ]
    patternsToMatch: [
      '/*'
    ]
    forwardingProtocol: 'HttpsOnly'
    httpsRedirect: 'Enabled'
    linkToDefaultDomain: 'Enabled'
    enabledState: 'Enabled'
  }
}

// The Standard tier takes custom rules only. Prevention mode blocks; the block answer is 429, so a client sees what
// happened and a well-behaved one backs off.
resource wafPolicy 'Microsoft.Network/FrontDoorWebApplicationFirewallPolicies@2024-02-01' = {
  name: wafPolicyName
  location: 'global'
  tags: tags
  sku: {
    name: 'Standard_AzureFrontDoor'
  }
  properties: {
    policySettings: {
      enabledState: 'Enabled'
      mode: 'Prevention'
      requestBodyCheck: 'Disabled'
      customBlockResponseStatusCode: 429
      customBlockResponseBody: base64('Too many requests. Try again in a minute.')
    }
    customRules: {
      rules: [
        {
          name: 'RateLimitPerClient'
          enabledState: 'Enabled'
          priority: 100
          ruleType: 'RateLimitRule'
          rateLimitDurationInMinutes: 1
          rateLimitThreshold: rateLimitPerMinute
          action: 'Block'
          // Not operator 'Any': the rule written that way did not block (tdd, Dec 3 2026: 4,000 requests in a minute from one
          // address, no 429, an hour after the policy existed). Every request URL contains a slash.
          matchConditions: [
            {
              matchVariable: 'RequestUri'
              operator: 'Contains'
              negateCondition: false
              matchValue: ['/']
              transforms: []
            }
          ]
        }
        {
          // The same limit, matched on the request method, in case the match on the URL is the one that does not apply.
          name: 'RateLimitPerClientByMethod'
          enabledState: 'Enabled'
          priority: 110
          ruleType: 'RateLimitRule'
          rateLimitDurationInMinutes: 1
          rateLimitThreshold: rateLimitPerMinute
          action: 'Block'
          matchConditions: [
            {
              matchVariable: 'RequestMethod'
              operator: 'Equal'
              negateCondition: false
              matchValue: ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS']
              transforms: []
            }
          ]
        }
      ]
    }
  }
}

resource security 'Microsoft.Cdn/profiles/securityPolicies@2024-02-01' = {
  parent: profile
  name: 'waf'
  properties: {
    parameters: {
      type: 'WebApplicationFirewall'
      wafPolicy: {
        id: wafPolicy.id
      }
      associations: [
        {
          domains: [
            {
              id: endpoint.id
            }
          ]
          patternsToMatch: [
            '/*'
          ]
        }
      ]
    }
  }
}

output endpoint object = {
  deployable: deployable
  profile: profile.name
  url: 'https://${endpoint.properties.hostName}'
  wafPolicy: wafPolicy.name
  rateLimitPerMinute: rateLimitPerMinute
}
