# Website AI Assistant

Vancouver Laser's WordPress widget sends questions to a FastAPI backend.
The backend retrieves clinic content from Qdrant and uses OpenAI to generate
answers. Staff tools include inquiries, chat analytics, and a separate internal
assistant.

| Component | Location |
| --- | --- |
| Public widget | [simple_frontend.html](vl-rag-assistant/simple_frontend.html) |
| API and staff tools | [Backend README](vl-rag-assistant/backend/README.md) |
| WordPress ingestion | [Knowledge scripts](vl-rag-assistant/scripts/) |
| Backend deployment | [GitHub Actions and Azure](docs/azure-github-actions.md) |

## Local development

The backend uses Python 3.12. Its required settings are `OPENAI_API_KEY`,
`QDRANT_URL`, `QDRANT_API_KEY`, and `QDRANT_COLLECTION_NAME`. The configuration
loader reads environment variables first, then `vl-rag-assistant/.env`, then
`vl-rag-assistant/backend/.env`. The [environment template](.env.example)
lists the settings without credentials.

With the development settings in place, these commands start the API from
the repository root.

```sh
cd vl-rag-assistant/backend
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --reload
```

The local API serves [OpenAPI docs](http://127.0.0.1:8000/docs) and
[staff tools](http://127.0.0.1:8000/apps). See [tests](vl-rag-assistant/backend/README.md#tests)
for offline checks.

## WordPress widget

The HTML snippet embeds directly in an Elementor HTML widget or a WordPress
Custom HTML block that permits JavaScript. API keys stay on the backend.

| Page host | Chat endpoint |
| --- | --- |
| `localhost` or `127.0.0.1` | `http://127.0.0.1:8000/chat` |
| Hosted site | `https://vancouver-laser-api.yellowdesert-40ea49d6.westus2.azurecontainerapps.io/chat` |

The default production origins are `https://www.vancouverlaser.com` and
`https://vancouverlaser.com`. Development also allows localhost and 127.0.0.1
on port 5500. `ALLOWED_ORIGINS` replaces the defaults with a comma-separated
list of origins, including the scheme and port where applicable.

The [evaluation page](al_assistant_test.html) uses a separate WordPress REST
endpoint for reports. The public widget only needs the backend API.

## Website knowledge

The [knowledge library](vl-rag-assistant/backend/README.md#manual-knowledge-library)
manages individual pages and files. The bulk pipeline rebuilds embeddings for
a separately managed collection using `WP_BASE_URL`, `WP_USERNAME`,
`WP_APP_PASSWORD`, and the OpenAI and Qdrant settings.

The bulk pipeline runs from the `vl-rag-assistant` directory.

```sh
cd vl-rag-assistant
backend/.venv/bin/python -m pip install -r requirements.txt
backend/.venv/bin/python scripts/sync_knowledge.py --upload
```

The pipeline fetches, cleans, chunks, and embeds WordPress content. Each stage
requires fresh, nonempty output. Embedding incurs OpenAI usage even when
`--upload` is omitted. Uploads upsert matching Qdrant point IDs and leave
obsolete chunks in place.
