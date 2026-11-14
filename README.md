# Deterministic RAG Governor

Deterministic policy enforcement and audit for retrieval-augmented generation
(RAG) agents. The governor has no LLM in its decision path. It sits between an
agent/model stack and the user-facing response.

Every request passes through:

`identity -> noise gate -> loop gate -> exact cache -> retrieval cache ->
pre-charged spend -> RAG -> citation check -> release or hold -> hash-chained
log`

## What it helps with

- Model-agnostic integration for agents and model providers.
- Predictable identity, rate, spend, citation, caching, and audit controls.
- Reproducible evaluations and regression testing.
- Blocking answers that are not sufficiently supported by supplied sources.

## What it does not solve

- It is not containment, alignment, tamper-proof, credential-safe, or
	model-attesting.
- The current HTTP hook receives the model output after generation, so it does
	not prevent sensitive data exposure or wasted model inference beforehand.
- Citation checks are lexical heuristics, not proof of factual entailment. A
	model can quote a source accurately and still misinterpret it.
- Caller-supplied model and agent identifiers are not cryptographic attestation.

Use this as a deterministic governance boundary inside a broader security,
privacy, and adversarial-evaluation architecture.

## Current project status

This project is an initial-release deterministic control plane for agentic RAG
workloads. The current implementation is centered on a server-side governance
layer that evaluates request identity, noise level, loop cadence, exact and
retrieval cache hits, pre-charged spend, and citation quality before a response
is released. The live HTTP surface matches the runtime implementation in
`governor.py`, and the documented maintenance flows below are the supported ones.

## How to run

Set an operator key before starting the service. The Compose image is tagged
`deterministic-rag-governor:local` by default; deployments can select an image
repository and immutable release tag with `GOVERNOR_IMAGE_REPOSITORY` and
`GOVERNOR_IMAGE_TAG`.

```sh
printf 'GOVERNOR_OPERATOR_KEY=change-me\n' > .env
docker compose up -d --build
```

The compose stack starts FastAPI, Chroma persistence, and Ollama. On first
startup the `ollama-models` service downloads `llama3.2` and
`nomic-embed-text`; override `RAG_MODEL` or `RAG_EMBEDDING_MODEL` in `.env` to
use different Ollama models.

Run the deterministic golden and adversarial evaluation:

```sh
python tests/golden_set.py --json report.json
pytest -q tests/test_governor_golden.py
```

The runner writes a repeatable JSON report containing each expected decision,
observed decision, criterion, and reviewer perspective. A case passes only when
the observed decision exactly matches its expected decision; any mismatch makes
the runner and focused pytest fail. The report includes the original 27 checks
and 41 adversarial scenarios (67 checks, with loop sequences evaluated one event
at a time). Citation, noise, and loop sections report false-positive and
false-negative rates against the labeled cases. These rates describe this
hand-authored evaluation set, not a population-wide accuracy guarantee.

Run the HTTP hook tests locally:

```sh
python -m unittest tests.test_api_hook -v
```

Run one model through the governor:

```sh
MODEL_PROVIDER=openai \
MODEL_ID=gpt-4o-mini \
MODEL_API_KEY=your-api-key \
npm run test:model
```

`test:model` works with OpenAI-compatible chat-completions providers. Supported
provider aliases include `openai`, `groq`, `together`, `openrouter`, and
`ollama`. For any other provider, set `MODEL_PROVIDER=custom` and provide its
compatible endpoint with `MODEL_BASE_URL`:

```sh
MODEL_PROVIDER=custom \
MODEL_BASE_URL=https://your-provider.example/v1/chat/completions \
MODEL_ID=your-model-id \
MODEL_API_KEY=your-api-key \
npm run test:model
```

Optional inputs are `MODEL_QUERY`, `MODEL_SOURCE`, and `MODEL_AGENT_ID`. The API
key is read from the environment and is never printed. Native APIs that do not
implement the OpenAI-compatible chat-completions request and response shape
need a provider adapter before they can be used.

## How to use the universal hook

Any agent or model provider can submit its retrieval context and generated
answer to `POST /govern`. Register the agent first:

```sh
curl -X POST http://localhost:8000/admin/agent \
	-H 'content-type: application/json' \
	-H 'x-operator-key: change-me' \
	-d '{"agent_id":"demo-agent"}'

curl -X POST http://localhost:8000/govern \
	-H 'content-type: application/json' \
	-d '{
		"agent_id":"demo-agent",
		"query":"explain the audit trail",
		"source_chunks":["The control plane records every request in a hash chained audit log."],
		"answer":"The control plane records every request in a hash chained audit log."
	}'
```

The caller owns retrieval and generation. The governor applies its deterministic
controls to the submitted request and answer.

## Live RAG API

Register an agent with spend, ingest source documents, and query the real
Chroma/Ollama pipeline:

```sh
curl -X POST http://localhost:8000/admin/agent \
	-H 'content-type: application/json' \
	-H 'x-operator-key: change-me' \
	-d '{"agent_id":"rag-demo","initial_balance":10}'

curl -X POST http://localhost:8000/rag/ingest \
	-H 'content-type: application/json' \
	-H 'x-operator-key: change-me' \
	-d '{"documents":["The archive retention period is seven years."]}'

curl -X POST http://localhost:8000/rag/query \
	-H 'content-type: application/json' \
	-d '{"agent_id":"rag-demo","query":"What is the archive retention period?"}'
```

The query endpoint performs embedding-based retrieval and model generation, then
sends both through the same deterministic governor path as `/govern`. The
opt-in live integration test requires the stack to be running:

```sh
RUN_LIVE_RAG=1 python -m unittest tests.test_live_rag -v
```

The RAG path hashes the current Chroma document IDs, text, and metadata before
consulting either answer or retrieval caches. A collection change therefore
invalidates cached answers and retrieval results on the next query. The generic
`/govern` hook derives its cache version from the submitted source chunks.

## Expected results

For the valid example above, the response is similar to:

```json
{
	"released": true,
	"answer": "The control plane records every request in a hash chained audit log.",
	"source": "rag"
}
```

An unrelated answer using the same source is held:

```json
{
	"released": false,
	"answer": "This answer is unrelated to the supplied source.",
	"reason": "citation_check"
}
```

Other expected decisions include:

| Condition | Decision |
| --- | --- |
| Agent is not registered or inactive | `released: false`, `reason: identity` |
| Query has too little signal | `released: false`, `reason: noise_gate` |
| Fourth request in 300 seconds | `released: false`, `reason: loop_gate` |
| Agent balance is below one unit | `released: false`, `reason: precharged_spend` |
| Generation raises an exception after precharge | The unit is refunded, the failure is audit-logged, and the error propagates |
| Audit chain is valid | `GET /health` returns `chain_valid: true` |

A completed generation consumes its unit even when citation checks hold the
answer. Only a generation exception refunds the precharge.

## Operations and observability

The supported runtime endpoints are:

- `POST /admin/agent` registers an agent and optional starting balance.
- `POST /admin/refresh` clears the rate-limiter cycle after an operator action.
- `GET /admin/audit/checkpoint` exports the current chain head. Protect the
  endpoint with the operator key, and persist the response in an external
  append-only or immutable store on a regular schedule.
- `POST /admin/audit/checkpoint/verify` compares an externally retained
  `entry_count` and `head_hash` with the local audit log. A match confirms the
  retained prefix; it does not replace external checkpoint storage.
- `POST /govern` applies a deterministic check to caller-supplied source chunks
  and an answer.
- `POST /rag/ingest` adds documents to the persistent Chroma collection.
- `POST /rag/query` retrieves relevant chunks, generates a response, and runs it
  through the same governance checks as `/govern`.
- `GET /healthz` is a liveness check and returns `{"ok":true}`.
- `GET /readyz` checks SQLite availability and audit-chain integrity; it
  returns HTTP 503 if the service is not ready.
- `GET /health` remains available for the original chain-validity check.
- `GET /metrics` is available only when `PROMETHEUS_BEARER_TOKEN` is configured
  and the request includes the matching bearer token.

SQLite is the supported small-deployment backend. Run one governor instance
against its durable local database; do not share the SQLite file across hosts
or treat WAL mode as multi-node coordination. See
[the storage adapter design](./docs/storage-adapter.md) for the production
backend contract and migration prerequisites.

Request logs are newline-delimited JSON. Set `LOG_LEVEL` to configure the
server log level.

Set `SENTRY_DSN` on the server to enable Sentry error reporting. The SDK
disables default PII collection; do not expose the DSN to browser clients.
Configure Prometheus with
[prometheus.yml.example](./prometheus/prometheus.yml.example) and place the
same token in the configured `credentials_file`.

The guarded k6 script makes requests only to an HTTP(S) URL whose hostname
contains a distinct `staging` label:

```sh
k6 run -e STAGING_BASE_URL=https://governor.staging.example.com tests/load/staging.js
```

For image-based rollback instructions, including the effect of persistent
database state, see [docs/rollback.md](./docs/rollback.md).

## Python package and releases

Package metadata and the canonical version are in [pyproject.toml](./pyproject.toml).
Build a distribution locally with `python -m pip install build` followed by
`python -m build`. Publishing runs from version tags (`v<version>`) through
PyPI trusted publishing; configure the repository as a trusted publisher on
PyPI before creating a release tag.

## Baseline

The evaluation currently has 90 checks: 27 original baseline checks and 63
adversarial checks from 37 independently drafted scenarios across citation,
noise, and loop behavior. The adversarial scenarios were developed in separate
review streams; each report entry's author field identifies its reviewer
perspective, not an individual contributor. Expected pass/fail criteria are
stored alongside each case. The baseline thresholds are 90% quote overlap, 35%
prose overlap, and three requests per agent in a rolling 300-second window.
These checks evaluate deterministic behavior, not factual entailment or
instruction safety; citation overlap alone cannot establish either.

License: MIT.
