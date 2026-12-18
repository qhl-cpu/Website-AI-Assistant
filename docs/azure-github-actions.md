# Backend deployment

[Deploy backend to Azure](../.github/workflows/deploy-backend.yml) runs on
pushes to `main` that change `vl-rag-assistant/backend/**` or the workflow
itself. Manual runs also require `main`. Deployments run one at a time.
WordPress widget releases and Qdrant ingestion are separate processes.

## Azure resources

| Resource | Value |
| --- | --- |
| Resource group | `vl-rag-rg` |
| Container registry | `vlragregistry20261104.azurecr.io` |
| Container App | `vancouver-laser-api` |
| Revision mode | Single |

## Authentication and settings

GitHub Actions uses OIDC with the repository secrets `AZURE_CLIENT_ID`,
`AZURE_TENANT_ID`, and `AZURE_SUBSCRIPTION_ID`. The federated subject is
`repo:qhl-cpu/Website-AI-Assistant:ref:refs/heads/main`. The deployment
identity needs Container Apps Contributor on the resource group and Reader
and AcrPush on the registry. The Container App uses its own image-pull
credentials.

The Container App holds the production OpenAI, Qdrant, and DocumentDB
credentials. The workflow checks for the secret `chat-analytics-documentdb-uri`
and binds it to `CHAT_ANALYTICS_DOCUMENTDB_URI` in the new revision with
`APP_ENV=production`. The [analytics storage settings](../vl-rag-assistant/backend/README.md#azure-documentdb-for-chat-analytics)
describe the database permissions and network requirements.

## Build and verification

The GitHub runner builds a Linux AMD64 image, runs the backend suite against
DocumentDB Local with test credentials, and pushes the tested image tagged
with the commit SHA. The workflow waits for the new revision to become ready
and records its name, image, and URL in the run summary.

| Check | Coverage |
| --- | --- |
| `/health` | API availability |
| `/ready` | Qdrant access and required [knowledge indexes](../vl-rag-assistant/backend/README.md#manual-knowledge-library) for strict collections |
| Staff Chat Analytics report | DocumentDB connectivity and report queries, outside the automated checks |

A failed endpoint check marks the workflow as failed. An activated revision
remains in place until another deployment or a manual rollback.
