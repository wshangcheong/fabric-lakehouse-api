# Azure & Fabric Infrastructure Knowledge Transfer (KT) Guide

**Project:** `lakehouse-api` (`<WEBAPP-NAME>`)  
**Resource Group:** `<RESOURCE-GROUP-NAME>`  
**Purpose:** Operational runbook and architecture reference for maintaining, troubleshooting, and onboarding consumers to the Fabric Lakehouse REST API.

> **Important:** APIM is the public gateway; it does not run this API or connect
> directly to Fabric. FastAPI runs in Azure App Service. APIM validates the
> consumer token and forwards the request with its managed identity; the Web
> App's managed identity then queries Fabric.

---

## 1. End-to-End Architecture & Security Boundaries

This solution exposes curated Microsoft Fabric Lakehouse tables over REST without giving external consumers direct access to OneLake or storing client secrets in Azure App Settings.

```text
┌─────────────────────────────────────────────────────────────────────────┐
│ External Consumer (Script / Backend Service)                            │
│  • Authenticates with Consumer SPN (Client ID + X.509 Certificate)      │
│  • Scope: api://<CONSUMER-SPN-CLIENT-ID>/.default                       │
└────────────────────────────────────┬────────────────────────────────────┘
                                     │ HTTPS + Bearer Token (Consumer JWT)
                                     ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ Azure API Management — Basic v2 (<APIM-SERVICE-NAME>)                   │
│  1. Validates Consumer JWT (tenant, audience, & allowed consumer appid) │
│  2. Rate-limits per consumer appid (60 calls / 60 seconds)              │
│  3. Overwrites Authorization header with APIM Managed Identity token    │
└────────────────────────────────────┬────────────────────────────────────┘
                                     │ HTTPS + Bearer Token (APIM MI JWT)
                                     ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ Azure Web App — Linux Container (<WEBAPP-NAME>)                         │
│  1. App Service Easy Auth intercepts all requests at the edge           │
│     • Unauthenticated calls → 401 Unauthorized                          │
│     • Only accepts tokens where appid == <APIM-SERVICE-NAME> MI appId   │
│  2. FastAPI runs query via Web App System-Assigned Managed Identity     │
└────────────────────────────────────┬────────────────────────────────────┘
                                     │ TDS / ODBC (port 1433) + Web App MI
                                     ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ Microsoft Fabric Lakehouse (F64 Capacity — SQL Analytics Endpoint)      │
│  • OneLake Security enabled                                             │
│  • Web App Managed Identity (<WEBAPP-NAME>) assigned to read role       │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Azure & Entra ID Resource Inventory

| Component | Resource / Object Name | Purpose & Key Notes |
| :--- | :--- | :--- |
| **Azure Container Registry (ACR)** | `<ACR-NAME>.azurecr.io` | Stores Docker images (`<IMAGE-NAME>:<BuildId>` and `:latest`). |
| **Azure Web App (Linux)** | `<WEBAPP-NAME>` *(Basic B1–B3)* | Hosts the FastAPI container (`WEBSITES_PORT=8000`). Uses System-Assigned Managed Identity for ACR pulls and Fabric SQL auth. |
| **Web App Easy Auth App Reg** | `<WEBAPP-AUTH-APP-REG-NAME>` (`<WEBAPP-AUTH-CLIENT-ID>`) | Entra ID App Registration protecting the Web App at the edge. |
| **Azure API Management** | `<APIM-SERVICE-NAME>` *(Basic v2)* | Public API gateway (`https://<APIM-SERVICE-NAME>.azure-api.net/<API-PATH-SUFFIX>`). Subscription keys disabled; relies on Entra ID JWT validation. |
| **Consumer App Registration** | `<CONSUMER-SPN-NAME>` (`<CONSUMER-SPN-CLIENT-ID>`) | Entra ID App Registration used by external consumer with X.509 certificate auth. Exposes `api://<CONSUMER-SPN-CLIENT-ID>`. |
| **Azure DevOps Service Connection** | `<ADO-SERVICE-CONNECTION-NAME>` | Service connection used by `azure-pipelines.yml` to build, deploy, and sync APIM. |

---

## 3. Recreate the Setup in Another Environment

These steps configure the existing architecture; they do not estimate its
cost. If starting with an empty resource group, create the resources below
first. Confirm regional availability and pricing for the selected SKUs.

1. Create a resource group and ACR. The registry name must be globally unique.

   ```bash
   az group create --name <RESOURCE-GROUP-NAME> --location <AZURE-REGION>
   az acr create --resource-group <RESOURCE-GROUP-NAME> --name <ACR-NAME> --sku Basic --admin-enabled false
   ```

2. In the Azure portal, create a **Linux App Service plan** and a **Web App**
   configured for a custom container. The selected plan must support **Always
   On**.
3. Create an **API Management** instance in a supported region and select the
   required SKU (the current environment uses Basic v2). APIM provisioning
   can take time. Ensure APIM can reach the Web App over HTTPS. If either is
   private-network-only, use a network design and build agent that can reach
   it.

The commands below use Azure CLI (for example, in Azure Cloud Shell Bash).

Before starting, collect the values represented by the placeholders in this
guide and update the variables at the top of `azure-pipelines.yml` for the
target environment. The API ID and URL suffix must be unique within that APIM
instance.

### A. Configure ACR and Web App image pulls

Use the Web App's system-assigned managed identity for image pulls. Do not
enable ACR admin credentials or put a registry password in App Settings.

1. Ensure the registry accepts Microsoft Entra ARM-audience tokens, as required
   for managed-identity image pulls:

   ```bash
   az acr config authentication-as-arm show -r <ACR-NAME>
   az acr config authentication-as-arm update -r <ACR-NAME> --status enabled
   ```

2. Enable the Web App identity. The command prints its principal ID:

   ```bash
   az webapp identity assign --resource-group <RESOURCE-GROUP-NAME> --name <WEBAPP-NAME> --query principalId --output tsv
   ```

3. Assign the Web App identity permission to pull images from ACR. Retrieve
   the registry resource ID, then create the role assignment. In the Azure
   portal, use **Access control (IAM) > Add role assignment** to assign the
   role to the Web App identity instead. For registries using **RBAC + ABAC
   Repository Permissions**, use **Container Registry Repository Reader**;
   `AcrPull` isn't honored in that mode.

   ```bash
   az acr show --resource-group <RESOURCE-GROUP-NAME> --name <ACR-NAME> --query id --output tsv
   az role assignment create --assignee-object-id <WEBAPP-PRINCIPAL-ID> --assignee-principal-type ServicePrincipal --scope <ACR-RESOURCE-ID> --role AcrPull
   ```

4. Configure App Service to use that identity for ACR pulls:

   ```bash
   az webapp config set --resource-group <RESOURCE-GROUP-NAME> --name <WEBAPP-NAME> --generic-configurations '{"acrUseManagedIdentityCreds": true}'
   ```

5. Configure the Web App's container image as
   `<ACR-NAME>.azurecr.io/<IMAGE-NAME>:<tag>` and set `WEBSITES_PORT=8000`.
   The pipeline changes the image tag on each deployment.

### B. Create the Azure DevOps service connection

1. In Azure DevOps, open **Project settings > Service connections > New
   service connection > Azure Resource Manager**. Choose **Workload identity
   federation (automatic)**, select the target subscription and resource
   group, and name it exactly as `azureSubscription` in
   `azure-pipelines.yml`. Workload identity federation avoids a stored client
   secret.
2. Authorize the pipeline to use this service connection. If Azure DevOps
   doesn't create role assignments automatically, have an Azure administrator
   assign the service connection's Entra service principal these roles:
   - **Container Registry Tasks Contributor** on ACR, for `az acr build`.
   - **AcrPush** on ACR, for image write access when the registry uses RBAC
     Registry Permissions. With ABAC Repository Permissions, use the matching
     repository writer role and follow the ACR Tasks ABAC guidance.
   - **Website Contributor** on the Web App, to update its container image.
   - **API Management Service Contributor** on APIM, to import/update the API.

   These roles can instead be assigned at a broader resource-group scope if
   that matches the organization's access policy, but avoid granting
   **Owner**. A separate Azure administrator must grant the Web App identity
   its ACR pull role; the pipeline identity shouldn't be given permission to
   assign roles.
3. If the Azure DevOps project restricts pipeline access to service
   connections, explicitly authorize this pipeline under the service
   connection's **Pipeline permissions**.

### C. Configure APIM as the gateway

1. Enable the APIM instance's **system-assigned managed identity**.
2. Import the FastAPI OpenAPI document as an API. The pipeline imports it after
   each build. Set the desired API ID, path suffix, and
   `subscription-required=false`.
3. Open **APIs > <APIM-API-ID> > Settings** and verify:
   - **API URL suffix:** `<API-PATH-SUFFIX>`
   - **Subscription required:** Off
   The gateway URL shown on the APIM instance's **Overview** page is the
   client-facing host.
4. Configure the API's **All operations > Inbound processing** policy using
   the example in section 4.C. Create APIM named values `entra-tenant-id`,
   `consumer-client-id`, and `webapp-auth-client-id` with the corresponding
   Entra IDs. The Web App auth app's Application ID URI must be an allowed
   Easy Auth audience; the policy uses that same URI when requesting an APIM
   managed-identity token.
5. In Web App **Authentication**, require authentication and HTTP 401 for
   unauthenticated requests. Allow the APIM managed identity's **Application
   (client) ID** as a client application, and allow the Web App auth
   Application ID URI as a token audience. Do not use the managed identity's
   object ID for the client application restriction.
6. Configure a consumer Entra app to request tokens for
   `api://<CONSUMER-SPN-CLIENT-ID>/.default`. The caller's token audience and
   client application ID must match the values allowed by the APIM policy.

---

## 4. Configuration Breakdown (How Each Piece Is Wired)

### A. Entra ID App Registrations
1. **Consumer App Registration (`<CONSUMER-SPN-CLIENT-ID>`):**
   - **Certificates & secrets:** Stores the consumer's public X.509 certificate (no client secrets stored in production).
   - **Expose an API:** Application ID URI set to `api://<CONSUMER-SPN-CLIENT-ID>` so Entra ID can issue tokens scoped to APIM.
2. **Web App Easy Auth App Registration (`<WEBAPP-AUTH-APP-REG-NAME>` / `<WEBAPP-AUTH-CLIENT-ID>`):**
   - Protects `<WEBAPP-NAME>.azurewebsites.net` so only APIM's Managed Identity can call the backend directly.

---

### B. Azure Web App (`<WEBAPP-NAME>`)
1. **Identity (`Settings > Identity > System assigned`):**
   - **Status:** `On`
   - **Used for:** Pulling images from `<ACR-NAME>` (`AcrPull` role, or the ABAC-equivalent repository reader role) and authenticating to Fabric SQL (`DefaultAzureCredential()`).
   - For CLI setup, see [Configure ACR and Web App image pulls](#a-configure-acr-and-web-app-image-pulls).
2. **Environment Variables (`Settings > Environment variables`):**
   - `WEBSITES_PORT = 8000`
   - `FABRIC_SQL_SERVER = <FABRIC-WORKSPACE-SQL-ENDPOINT>.datawarehouse.fabric.microsoft.com,1433`
   - `FABRIC_SQL_DATABASE = <FABRIC-LAKEHOUSE-NAME>`
   - *Important:* Do **not** set `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`, or `ENABLE_DEV_ENDPOINTS` here. Leaving them unset ensures `DefaultAzureCredential()` uses Managed Identity and dev routes (`/query`, `/tables`, `/queries`) stay disabled.
3. **General Settings (`Settings > Configuration > General settings`):**
   - **Always On:** `On` *(Prevents Basic-tier container cold starts after 20 minutes of inactivity).*
   - **SCM Basic Auth Publishing Credentials:** `Off` (deployments happen via ARM in Azure DevOps).
4. **Authentication / Easy Auth (`Settings > Authentication`):**
   - **Provider:** Microsoft (`<WEBAPP-AUTH-APP-REG-NAME>` / `<WEBAPP-AUTH-CLIENT-ID>`)
   - **App Service authentication:** `Enabled`
   - **Restrict access:** `Require authentication` *(App Service handles sign-in)*
   - **Unauthenticated requests:** `HTTP 401 Unauthorized: recommended for APIs`
   - **Allowed token audiences:** `<WEBAPP-AUTH-CLIENT-ID>` and `api://<WEBAPP-AUTH-CLIENT-ID>`
   - **Client application requirement:** `Allow requests from specific client applications` → set to **`<APIM-SERVICE-NAME>` Managed Identity's Application ID (`appId`)** *(from Entra ID > Enterprise Applications > Managed Identities, NOT its Object ID)*.
   - **Enterprise App (`<WEBAPP-AUTH-APP-REG-NAME>`) > Properties > Assignment required?:** `No` *(Access is enforced via the Allowed client applications list above).*

---

### C. Azure API Management (`<APIM-SERVICE-NAME>`)
1. **Managed Identity (`Security > Managed identities > System assigned`):**
   - **Status:** `On`
2. **API Settings (`APIs > <APIM-API-ID> > Settings`):**
   - **API URL suffix:** `<API-PATH-SUFFIX>`
   - **Subscription required:** `Unchecked` (`false`) — authentication is enforced solely via Entra ID JWTs.
   - **Products:** Not attached to any subscription-enforced Product.
3. **Inbound Policy (`APIs > <APIM-API-ID> > All operations > Inbound processing`):**

   Validate the caller's Entra token before replacing it with APIM's managed
   identity token for the Web App.

   ```xml
   <policies>
       <inbound>
           <base />
           <validate-azure-ad-token tenant-id="{{entra-tenant-id}}" failed-validation-httpcode="401" failed-validation-error-message="Unauthorized. Invalid or missing token.">
               <client-application-ids>
                   <application-id>{{consumer-client-id}}</application-id>
               </client-application-ids>
               <audiences>
                   <audience>api://{{consumer-client-id}}</audience>
               </audiences>
           </validate-azure-ad-token>
           <rate-limit-by-key calls="60" renewal-period="60" counter-key="@(context.Request.Headers.GetValueOrDefault(&quot;Authorization&quot;, &quot;&quot;).AsJwt()?.Claims.GetValueOrDefault(&quot;appid&quot;, &quot;unknown&quot;))" />
           <authentication-managed-identity resource="api://{{webapp-auth-client-id}}" />
       </inbound>
       <backend>
           <base />
       </backend>
       <outbound>
           <base />
       </outbound>
       <on-error>
           <base />
       </on-error>
   </policies>
   ```
   > **Policy order matters:** Token validation and rate limiting must happen
   > before `authentication-managed-identity`, because that policy replaces the
   > incoming `Authorization` header with APIM's token for the backend.

---

### D. Microsoft Fabric Lakehouse
1. **Workspace / Item Permissions:**
   - The Web App Managed Identity (`<WEBAPP-NAME>`) is added to the Fabric Workspace (**Viewer**) or Lakehouse (**ReadData**).
   - Fabric Tenant Setting **Service principals can use Fabric APIs** is enabled.
2. **OneLake Security (`Lakehouse > Manage OneLake security`):**
   - `<WEBAPP-NAME>` (Web App Managed Identity) is assigned to the read role covering the exposed `dbo.patient*` tables.
3. **Post-Cutover Hygiene:**
   - Ensure any legacy consumer SPN (`<CONSUMER-SPN-CLIENT-ID>`) permissions on the Fabric Workspace/Lakehouse are revoked once migrated to APIM.

---

### E. CI/CD Pipeline (`azure-pipelines.yml`)

The YAML file alone does not register a pipeline in Azure DevOps. Create the
pipeline definition once:

1. In Azure DevOps, open **Pipelines > New pipeline**, select **GitHub**, and
   authorize Azure Pipelines to access this repository if prompted.
2. Select this repository, choose **Existing Azure Pipelines YAML file**, set
   the branch to `main`, and select `/azure-pipelines.yml`.
3. Before selecting **Run**, confirm the Azure resources, YAML variables, and
   service-connection permissions above are ready. The first run performs the
   deployment. Authorize the pipeline to use the service connection if
   prompted.
4. Confirm the pipeline is enabled and its run succeeds. After registration,
   pushes to `main` trigger it according to the `trigger` block in the YAML.

The service connection setup is described in [Create the Azure DevOps service connection](#b-create-the-azure-devops-service-connection).
Pushing to `main` triggers the registered pipeline using the connection named
by `azureSubscription` in `azure-pipelines.yml`:
1. **Build & Push (`az acr build`):** Builds the Docker image in `<ACR-NAME>`, tagged with `$(Build.BuildId)` and `latest`.
2. **Deploy (`az webapp config container set`):** Updates `<WEBAPP-NAME>` to run the new `$(Build.BuildId)` image tag.
3. **Generate OpenAPI (`uv run`):** Extracts `openapi.json` directly from FastAPI (`app.openapi()`).
4. **Import OpenAPI (`az apim api import`):** Updates the APIM API operations, path, and subscription-key setting. The inbound APIM policy is configured separately and should be checked after an import.

Before running the pipeline in another environment, update these YAML variables:
`azureSubscription`, `resourceGroupName`, `acrName`, `imageName`,
`webAppName`, `apimServiceName`, `apimApiId`, and `apimApiPath`. The pipeline
file is the source of truth for the exact import command arguments.

If the registry uses ABAC Repository Permissions, the pipeline's `az acr build`
command might also need `--source-acr-auth-id [caller]`; use the ACR role and
task guidance for that registry's permission mode.

---

## 5. Microsoft Setup References

- [Configure App Service to pull an ACR image with a managed identity](https://learn.microsoft.com/azure/app-service/configure-custom-container#use-managed-identity-to-pull-an-image-from-azure-container-registry)
- [ACR RBAC roles and permissions](https://learn.microsoft.com/azure/container-registry/container-registry-rbac-built-in-roles-overview)
- [ACR ABAC repository permissions](https://learn.microsoft.com/azure/container-registry/container-registry-rbac-abac-repository-permissions)
- [Create an Azure Resource Manager service connection with workload identity federation](https://learn.microsoft.com/azure/devops/pipelines/library/connect-to-azure?view=azure-devops)
- [APIM `validate-azure-ad-token` policy](https://learn.microsoft.com/azure/api-management/validate-azure-ad-token-policy)
- [APIM `authentication-managed-identity` policy](https://learn.microsoft.com/azure/api-management/authentication-managed-identity-policy)
