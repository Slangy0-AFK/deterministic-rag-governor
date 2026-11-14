# Contributing

## Development setup

Use Python 3.11 or later. Install the application dependencies and test tools:

```sh
python -m pip install -r requirements.txt
python -m pip install pytest bandit build
```

For local service validation, start the stack and keep the operator key in a
local `.env` file that is not committed:

```sh
printf 'GOVERNOR_OPERATOR_KEY=change-me\n' > .env
docker compose up -d --build
```

Run the checks before submitting a change:

```sh
pytest -q
bandit -r governor.py model_test_runner.py -ll
python -m build
```

The deterministic evaluation fixtures live in `tests/golden_set.py` and the
author-attributed citation and gate scenarios live in
`tests/adversarial_citation_cases.py` and `tests/adversarial_gate_cases.py`.
Every adversarial case must include an expected decision and a criterion that
explains it. The generated report records false-positive and false-negative
rates against these labeled cases; do not present those test-set metrics as
production accuracy estimates. Validate changes and refresh the checked-in report with:

```sh
python tests/golden_set.py --json report.json
pytest -q tests/test_governor_golden.py
```

The live RAG integration test requires the Docker Compose stack and an Ollama
model; it is opt-in with `RUN_LIVE_RAG=1`. The API hook tests are safe to run
without a live provider, while the golden set and live RAG checks exercise the
deterministic request path and audit chain. Do not put API keys, operator keys,
or production data in commits, test fixtures, or logs.

## Pull requests

Keep changes focused, include tests for behavior changes, update user-facing
documentation where needed, and describe operational impact and validation in
the pull request. When a change affects the HTTP surface, health checks, or
release flow, update the relevant README and operational docs in the same
change set.
