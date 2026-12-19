param prefix string
param location string = resourceGroup().location
@description('Resource ID of a Log Analytics workspace for centralized API and worker logs.')
param logAnalyticsWorkspaceId string = ''

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${prefix}-env'
  location: location
  properties: {
    appLogsConfiguration: {
      destination: empty(logAnalyticsWorkspaceId) ? 'none' : 'azure-monitor'
    }
  }
}

resource environmentLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (!empty(logAnalyticsWorkspaceId)) {
  name: 'virgo-console-and-system'
  scope: environment
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logAnalyticsDestinationType: 'Dedicated'
    logs: [for category in ['ContainerAppConsoleLogs', 'ContainerAppSystemLogs']: {
      category: category
      enabled: true
    }]
  }
}

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: '${prefix}-vault'
  location: location
  properties: {
    tenantId: tenant().tenantId
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: true
    enablePurgeProtection: true
  }
}

var roles = ['api', 'worker']
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = [for role in roles: {
  name: '${prefix}-${role}'
  location: location
}]

resource vaultAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (role, index) in roles: {
  name: guid(vault.id, identity[index].id, 'secrets-user')
  scope: vault
  properties: {
    principalId: identity[index].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
  }
}]

output vaultUri string = vault.properties.vaultUri
