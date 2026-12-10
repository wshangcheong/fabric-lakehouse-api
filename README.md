# Fabric Lakehouse REST API

A REST API for securely exposing curated data from a Microsoft Fabric Lakehouse
through a FastAPI service.

The project demonstrates an API-first integration pattern for Fabric SQL
analytics endpoints, Azure identity authentication, and Azure API Management.

## Overview

The service provides health checks, curated patient-data lookups, and
development-only SQL tooling. Production access is intended to be mediated by
an API gateway and protected by Microsoft Entra ID.

Typical request flow:

```text
Client
  -> API gateway
  -> FastAPI container
  -> Microsoft Fabric SQL analytics endpoint
```

In Azure, authentication is based on managed identities. The API does not require
stored Fabric credentials in application configuration.

## Features

- FastAPI with interactive OpenAPI documentation
- Microsoft Entra ID authentication support
- Microsoft Fabric SQL analytics endpoint integration
- Managed Identity authentication through `DefaultAzureCredential`
- Parameterized SQL queries
- Readiness and liveness health endpoints
- Optional development-only database inspection routes
- Container deployment through Azure App Service

## API Summary

| Method | Path | Description |
|---|---|---|
| `GET` | `/healthz` | Reports whether the service process is running. |
| `GET` | `/readyz` | Checks the service's data connection. |
| `POST` | `/patient` | Performs a curated patient lookup. |
| `POST` | `/patient-past-reg` | Looks up past-registration records. |
| `POST` | `/patient/registered-since` | Finds registrations after a supplied timestamp. |
| `POST` | `/patient-bill-info` | Retrieves curated billing information. |

Request and response schemas are available in the runtime OpenAPI document at
`/openapi.json`; interactive documentation is available at `/docs` when the
service is running and accessible to you.

Development-only routes are disabled by default and should not be enabled in
production.

## Run Locally

### Prerequisites

- Python and `uv`
- Microsoft ODBC Driver 18 for SQL Server
- Access to a Microsoft Fabric Lakehouse SQL analytics endpoint
- Azure CLI or an Azure identity with appropriate Fabric permissions

### Setup

```powershell
Copy-Item .env.example .env
```

Configure the local environment with the SQL server and database names for your
Fabric endpoint, then start the application:

```powershell
uv sync
uv run python -m uvicorn app.main:app --reload
```

Open `http://localhost:8000/docs` for the interactive API documentation.

## Configuration

Configure deployment-specific values as environment variables. Do not commit
tenant IDs, client secrets, certificates, connection strings, or other
credentials to the repository.

The local configuration can use Azure CLI authentication. Production
deployments can use a system-assigned managed identity.

## Development Mode

Set `ENABLE_DEV_ENDPOINTS=true` only in a local or isolated development
environment. This enables diagnostic routes for database inspection and
executing configured read-only queries.

Development routes must remain disabled in deployed environments.

## Deployment

The included Docker and Azure pipeline configuration support containerized
deployment to Azure App Service.

A production deployment should additionally use:

- Microsoft Entra ID authentication
- HTTPS-only access
- A restricted API gateway configuration
- Managed identity access to Fabric
- Least-privilege network and Fabric permissions
- Secret-free application settings

The repository does not contain credentials or organization-specific
resource names.

## Security

- Keep `.env` and secret-bearing files out of source control.
- Use managed identities wherever possible.
- Authenticate API consumers before forwarding requests.
- Bind SQL parameters instead of interpolating request values.
- Keep diagnostic and ad-hoc query endpoints disabled in production.
- Apply gateway throttling and authorization appropriate for the deployment.

## Project Structure

```text
app/
  main.py       FastAPI routes and application models
  db.py         Database connection and row conversion
  queries.py    Configured named queries
  config.py     Application settings
docs/
azure-pipelines.yml
Dockerfile
```

## License

Add a license that matches how you intend others to use this project.
