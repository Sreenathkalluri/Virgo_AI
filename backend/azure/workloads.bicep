param prefix string
param location string = resourceGroup().location
param image string
param frontendOrigin string
@description('Environment variable to Key Vault secret name mapping shared by the API and worker.')
param appSecrets object
param registryServer string = ''
param registryName string = ''
@description('Optional namespace for draining events sent by an earlier deployment.')
param legacyServiceBusNamespace string = ''
param apiCpu string = '0.5'
param workerCpu string = '0.5'
param apiMemory string = '1Gi'
param workerMemory string = '1Gi'
@minValue(1)
param apiMaxReplicas int = 1
@minValue(1)
param workerReplicas int = 1
@minValue(1)
@maxValue(64)
param apiPmsPoolSize int = 8
@minValue(1)
@maxValue(64)
param apiAuthPoolSize int = 8
@minValue(1)
@maxValue(64)
param workerPmsPoolSize int = 8
@minValue(1)
@maxValue(16)
param workerReconcileConcurrency int = 2
@description('Enable after the configured Mews connection has passed a provider WebSocket test.')
param mewsWebSocketEnabled bool = false

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' existing = {
  name: '${prefix}-env'
}
resource vault 'Microsoft.KeyVault/vaults@2023-07-01' existing = {
  name: '${prefix}-vault'
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = if (!empty(registryName)) {
  name: registryName
}
var roles = ['api', 'worker']
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = [for role in roles: {
  name: '${prefix}-${role}'
}]
resource pull 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (role, i) in ['api', 'worker']: if (!empty(registryName)) {
  scope: registry
  name: guid(registry.id, identity[i].id, 'acr-pull')
  properties: {
    principalId: identity[i].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')
  }
}]

var configuredSecrets = items(appSecrets)
var secretEnvironment = [for item in items(appSecrets): { name: item.key, secretRef: item.value }]
var apiHostname = '${prefix}-api.${environment.properties.defaultDomain}'
var apiProbes = [for probe in ['Startup', 'Liveness', 'Readiness']: {
  type: probe
  httpGet: {
    path: probe == 'Readiness' ? '/ready' : '/health'
    port: 8000
    httpHeaders: [{ name: 'Host', value: apiHostname }]
  }
  initialDelaySeconds: 5
  periodSeconds: 10
  timeoutSeconds: 8
  failureThreshold: probe == 'Startup' ? 10 : 3
}]
resource apps 'Microsoft.App/containerApps@2024-03-01' = [for (role, i) in ['api', 'worker']: {
  name: '${prefix}-${role}'
  location: location
  identity: { type: 'UserAssigned', userAssignedIdentities: { '${identity[i].id}': {} } }
  properties: {
    managedEnvironmentId: environment.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: role == 'api' ? { external: true, transport: 'auto', targetPort: 8000, allowInsecure: false } : null
      registries: empty(registryServer) ? [] : [{ server: registryServer, identity: identity[i].id }]
      secrets: [for item in configuredSecrets: {
        name: item.value
        keyVaultUrl: '${vault.properties.vaultUri}secrets/${item.value}'
        identity: identity[i].id
      }]
    }
    template: {
      scale: {
        minReplicas: role == 'worker' ? workerReplicas : 1
        maxReplicas: role == 'worker' ? workerReplicas : apiMaxReplicas
      }
      containers: [{
        name: role
        image: image
        command: role == 'worker' ? ['python', '-m', 'pms_worker'] : null
        env: concat(secretEnvironment, [
          { name: 'AZURE_CLIENT_ID', value: identity[i].properties.clientId }
          { name: 'PMS_BACKGROUND_WORKER', value: role == 'worker' ? '1' : '0' }
          { name: 'PMS_BACKGROUND_READS', value: '1' }
          { name: 'PMS_DB_POOL_SIZE', value: string(role == 'worker' ? workerPmsPoolSize : apiPmsPoolSize) }
          { name: 'AUTH_DB_POOL_SIZE', value: string(apiAuthPoolSize) }
          { name: 'PMS_MEWS_WEBSOCKET', value: mewsWebSocketEnabled ? '1' : '0' }
          { name: 'FRONTEND_ORIGIN', value: frontendOrigin }
          { name: 'APP_ENV', value: 'production' }
          { name: 'API_ALLOWED_HOSTS', value: apiHostname }
          { name: 'COOKIE_SECURE', value: 'true' }
        ], role == 'worker' ? [
          { name: 'PMS_RECONCILE_CONCURRENCY', value: string(workerReconcileConcurrency) }
        ] : [], role == 'worker' && !empty(legacyServiceBusNamespace) ? [
          { name: 'PMS_SERVICE_BUS_NAMESPACE', value: legacyServiceBusNamespace }
        ] : [])
        resources: {
          cpu: json(role == 'api' ? apiCpu : workerCpu)
          memory: role == 'api' ? apiMemory : workerMemory
        }
        probes: role == 'api' ? apiProbes : []
      }]
    }
  }
  dependsOn: [pull]
}]

output apiUrl string = 'https://${apps[0].properties.configuration.ingress.fqdn}'
