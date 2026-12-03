# lakehouse-api

REST API exposing curated patient data from a **Microsoft Fabric Lakehouse** over
the lakehouse's SQL analytics endpoint.

In Azure, the app authenticates to Fabric using its **App Service System-Assigned
Managed Identity** (`DefaultAzureCredential`) with **OneLake Security** enabled.
Inbound traffic is locked down with **App Service Authentication (Easy Auth)** and
fronted by **Azure API Management (APIM)** using subscriptionless Entra ID JWT
authentication.

---

## Architecture Overview

```text
External Consumer (Entra ID JWT — Certificate Auth, No Subscription Key)
        │
        ▼
Azure API Management (APIM)
  ├─ Validates consumer Entra ID token & rate-limits per appid (60 req/min)
  └─ Swaps Authorization header for APIM Managed Identity Bearer token
        │
        ▼
Azure Web App (Linux Container — FastAPI)
  ├─ App Service Easy Auth rejects unauthenticated traffic (401)
  └─ Queries Fabric SQL endpoint via Web App Managed Identity
        │
        ▼
Microsoft Fabric Lakehouse (OneLake Security enabled)
```

---

## Prerequisites (Local)

- [uv](https://astral.sh) (`uv --version` should report a version)
- **Microsoft ODBC Driver 18 for SQL Server** installed locally
  (needed by `pyodbc` at connect time; `pyodbc` itself installs as a wheel)
- Azure CLI (`az login`) or an Entra service principal with access to the Fabric lakehouse

### Fabric Side

1. In the Fabric workspace, open the Lakehouse → **Settings → SQL analytics
   endpoint** and copy the server value
   (e.g. `<FABRIC-WORKSPACE-SQL-ENDPOINT>.datawarehouse.fabric.microsoft.com,1433`).
2. Grant the Web App's **System-Assigned Managed Identity** (`<WEBAPP-NAME>`)
   access to the Fabric workspace/lakehouse (**Viewer** or **ReadData**) and
   assign it to the appropriate **OneLake Security** role.
3. Ensure the Fabric tenant setting **Service principals can use Fabric APIs**
   is enabled.

---

## Run Locally

```powershell
Copy-Item .env.example .env
# Edit .env:
#   FABRIC_SQL_SERVER=<FABRIC-WORKSPACE-SQL-ENDPOINT>.datawarehouse.fabric.microsoft.com,1433
#   FABRIC_SQL_DATABASE=<FABRIC-LAKEHOUSE-NAME>
#   ENABLE_DEV_ENDPOINTS=true
#   (Optional for local SPN auth if not using `az login`: AZURE_TENANT_ID, AZURE_CLIENT_ID, AZURE_CLIENT_SECRET)

uv sync                                      # create .venv + uv.lock, install deps
uv run python -m uvicorn app.main:app --reload
```

Open http://localhost:8000/docs for the interactive Swagger UI.

---

## API Reference

The local base URL is `http://localhost:8000`. In Azure, use the API URL
published through APIM. The production API requires the authentication
configured for the environment. Requests with JSON bodies should include
`Content-Type: application/json`.

Interactive API documentation is available at `/docs`; the OpenAPI document is
at `/openapi.json`. Dev-only endpoints appear there only when
`ENABLE_DEV_ENDPOINTS=true`.

### Always-available endpoints

| Method | Path | Request | Description |
|---|---|---|---|
| `GET` | `/` | — | Returns the service name and paths of currently enabled endpoints. |
| `GET` | `/healthz` | — | Liveness check; does not connect to Fabric. |
| `GET` | `/readyz` | — | Readiness check; authenticates and runs `SELECT 1` against Fabric. |
| `POST` | `/patient` | Patient lookup body | Returns patient rows with diagnosis arrays and progress notes. |
| `POST` | `/patient/registered-since` | Registration date body | Returns patient keys whose `RegDate` is on or after the given time. |
| `POST` | `/patient-bill-info` | Patient lookup body | Returns bill headers with their detail rows. |

#### `GET /`

Returns the application name and active route paths. The dev-only paths are
included only when dev endpoints are enabled.

#### `GET /healthz` and `GET /readyz`

`/healthz` returns `{"status":"ok"}` when the process is responding.
`/readyz` returns `{"status":"ready"}` only when the Fabric data connection
works; authentication, network, or SQL failures return `503`.

#### Patient lookup body

Both `POST /patient` and `POST /patient-bill-info` accept a `lookups` array
with 1–700 entries. Each entry is
`FacilityCode|PID|VisitNumber`; the three values must be non-empty.

```json
{
  "lookups": [
    "FACILITY_CODE|PATIENT_ID|VISIT_NUMBER",
    "FACILITY_CODE_2|PATIENT_ID_2|VISIT_NUMBER_2"
  ]
}
```

For example, submit this JSON body to `POST /patient`:

```http
POST /patient
Content-Type: application/json

{
  "lookups": ["FACILITY_CODE|PATIENT_ID|VISIT_NUMBER"]
}
```

#### `POST /patient`

Looks up rows in `dbo.patient_viz_info`, then retrieves diagnosis data from
`dbo.patient_diagnosis` and progress notes from `dbo.patient_progressnotes`
and `dbo.patient_progressnotes_freetext`. The response contains the other
patient columns along with:

- `PrimaryICD`, `OtherICD`, and `Procedure`: JSON-text columns decoded into
  JSON arrays.
- `ProgressNotes`: an array with `ProgressNoteID`, `NoteType`,
  `ProgressNoteDateTime`, `DoctorName`, and `ProgressNoteDesc`. Each note ID
  has one matching free-text value; the API returns it as `ProgressNoteDesc`.

The result is returned in a `rows` array. No matches produce an empty array.

```json
{
  "rows": [
    {
      "FacilityCode": "FACILITY_CODE",
      "PID": "PATIENT_ID",
      "VisitNumber": "VISIT_NUMBER",
      "PrimaryICD": [],
      "OtherICD": [],
      "Procedure": [],
      "ProgressNotes": [
        {
          "ProgressNoteID": "NOTE_ID",
          "NoteType": "NOTE_TYPE",
          "ProgressNoteDateTime": "2026-12-01T10:30:00",
          "DoctorName": "DOCTOR_NAME",
          "ProgressNoteDesc": "NOTE_TEXT"
        }
      ]
    }
  ]
}
```

Malformed diagnosis JSON is reported as a `502` response rather than returned
as an invalid JSON string.

#### `POST /patient/registered-since`

Filters `dbo.patient_viz_info` by `RegDate >= since`. The request uses an
ISO 8601 datetime and the response contains only `FacilityCode`, `PID`, and
`VisitNumber` for matching records.

```http
POST /patient/registered-since
Content-Type: application/json

{
  "since": "2026-12-01T00:00:00"
}
```

#### `POST /patient-bill-info`

Uses the patient lookup body to find rows in `dbo.patient_billheader`. The
header's `ID` is returned as `BillHeaderID` and matched to
`patient_billdetail.BillHeaderID`. Each header contains a `BillDetails` array;
`FacilityCode` and `BillHeaderID` are used for matching but omitted from each
nested detail object.

Header fields: `FacilityCode`, `PID`, `VisitNumber`, `BillHeaderID`,
`BillDateTime`, `BillTotalAmount`, and `IsFinalBill`.

Detail fields: `ItemID`, `ItemCode`, `ItemDesc`, `Quantity`, `ReturnQuantity`,
`UnitPrice`, `Amount`, `OrderDate`, `OrderedDocRegNum`, and
`OrderedDoctorName`.

```json
{
  "rows": [
    {
      "FacilityCode": "FACILITY_CODE",
      "PID": "PATIENT_ID",
      "VisitNumber": "VISIT_NUMBER",
      "BillHeaderID": "BILL_HEADER_ID",
      "BillDateTime": "2026-12-01T10:00:00",
      "BillTotalAmount": 125.5,
      "IsFinalBill": true,
      "BillDetails": [
        {
          "ItemID": "ITEM_ID",
          "ItemCode": "ITEM_CODE",
          "ItemDesc": "ITEM_DESCRIPTION",
          "Quantity": 1,
          "ReturnQuantity": 0,
          "UnitPrice": 125.5,
          "Amount": 125.5,
          "OrderDate": "2026-12-01T09:30:00",
          "OrderedDocRegNum": "DOCTOR_ID",
          "OrderedDoctorName": "DOCTOR_NAME"
        }
      ]
    }
  ]
}
```

### Dev-only endpoints (`ENABLE_DEV_ENDPOINTS=true`)

These routes are disabled by default. Enable them for local development only;
they are intended for diagnostics and are not registered in the production
app when `ENABLE_DEV_ENDPOINTS=false`.

| Method | Path | How to use |
|---|---|---|
| `GET` | `/tables` | Lists base tables visible through the SQL analytics endpoint. |
| `GET` | `/queries` | Lists the named queries configured in `app/queries.py`. |
| `GET` | `/queries/{name}` | Runs a configured named query; request parameters are supplied in the URL. |
| `POST` | `/query` | Runs one ad-hoc, read-only `SELECT` or `WITH` statement. |

Examples:

- `GET /queries` lists available names and their declared parameters.
- `GET /queries/table_count` runs the table-count query.
- `GET /queries/patient_notes_top?limit=25` runs the named query with its
  required integer `limit`.
- `POST /query` accepts SQL and positional parameter values in the JSON body:

```json
{
  "sql": "SELECT TOP (?) * FROM dbo.patient_progressnotes_freetext",
  "params": [10]
}
```

The ad-hoc endpoint rejects multiple statements and statements not beginning
with `SELECT` or `WITH`. Bind user values through `?` placeholders; do not
concatenate them into SQL. Keep dev endpoints disabled in production.

---

## Deploy to Azure (App Service + APIM + Azure DevOps)

The container installs MS ODBC Driver 18 and runs `uvicorn` on port `8000`.
No client secrets are stored in App Settings or Key Vault—the App Service uses
its **System-Assigned Managed Identity** (`DefaultAzureCredential`) to pull
images from ACR and authenticate to Fabric.

### 1. App Settings

```powershell
az webapp config appsettings set -n <WEBAPP-NAME> -g <RESOURCE-GROUP-NAME> --settings `
  WEBSITES_PORT=8000 `
  FABRIC_SQL_SERVER=<FABRIC-WORKSPACE-SQL-ENDPOINT>.datawarehouse.fabric.microsoft.com,1433 `
  FABRIC_SQL_DATABASE=<FABRIC-LAKEHOUSE-NAME>
```

*(Ensure `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`, and `ENABLE_DEV_ENDPOINTS` are
**not** set in production App Settings, and ensure **Always On** is enabled under
Web App **General settings**).*

### 2. App Service Easy Auth & APIM Integration

1. **Web App Authentication (Easy Auth):**
   - Identity provider: **Microsoft Entra ID** (`<WEBAPP-AUTH-APP-REG-NAME>`).
   - Restrict access: **Require authentication** (`HTTP 401 Unauthorized: recommended for APIs`).
   - Allowed client applications: restricted to APIM's System-Assigned Managed Identity (`<APIM-SERVICE-NAME>`).
2. **APIM Inbound Policy:**
   - Validates incoming consumer Entra ID tokens (`validate-azure-ad-token`) and enforces per-SPN rate limits (`rate-limit-by-key` at 60 requests/min).
   - Replaces the consumer `Authorization` header with APIM's Managed Identity token (`authentication-managed-identity`) before forwarding to the Web App.
   - Subscription keys are disabled (`--subscription-required false`).

APIM is the gateway, not the API host: FastAPI runs in the Web App container,
and the Web App's managed identity queries Fabric. For the repeatable setup
including ACR permissions, the Azure DevOps workload-identity service
connection, and the complete APIM policy, see
[docs/AZURE-SETUP-AND-KT.md](docs/AZURE-SETUP-AND-KT.md).

### 3. CI/CD Pipeline (`azure-pipelines.yml`)

The YAML file must first be registered as an Azure DevOps pipeline: choose
**Pipelines > New pipeline > GitHub > Existing Azure Pipelines YAML file** and
select `/azure-pipelines.yml` on `main`. The first run deploys the app; after
the pipeline is created and enabled, pushes to `main` trigger it. See the
[Azure setup guide](docs/AZURE-SETUP-AND-KT.md) for service-connection
permissions and the full onboarding steps.

Pushing to `main` triggers **Azure DevOps** to:
1. Build and push the container image to ACR (`az acr build`) tagged with `$(Build.BuildId)` and `latest`.
2. Deploy the new container tag to Azure Web App (`az webapp config container set`).
3. Generate `openapi.json` via `uv` (`app.openapi()`).
4. Import `openapi.json` into APIM (`az apim api import --subscription-required false`), syncing the API operations. Configure the inbound APIM policy separately; see the [Azure setup guide](docs/AZURE-SETUP-AND-KT.md).

### 4. Sharing API Specs with Consumers

Because the APIM Developer Portal requires authentication, export the latest
OpenAPI v3 spec directly from APIM (`APIs → <APIM-API-ID> → ... → Export → OpenAPI v3 (JSON)`)
or via Azure CLI (`az apim api export`) when onboarding or updating external consumers.

---

## Security Notes

- **Zero stored secrets in production:** Both ACR pulls and Fabric SQL connections authenticate via Azure Managed Identities; external consumers authenticate via X.509 certificates.
- **Defense in depth:** Direct public calls to `*.azurewebsites.net` are blocked at the edge with `401 Unauthorized` by App Service Easy Auth; external callers must go through APIM.
- **Dev routes isolated:** `/query`, `/tables`, and `/queries` require `ENABLE_DEV_ENDPOINTS=true` and never exist in production builds.
- **Parameterized queries:** All user inputs are bound via `?` placeholders in `pyodbc`.
