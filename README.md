# Deterministic RAG Governor

Deterministic RAG Governor is a lightweight request-governance layer for AI agents that use document retrieval and answer generation. It evaluates agent identity, request quality, repetition, budget, source alignment, cache eligibility, and audit requirements before releasing a response.

## Core capabilities

- **Agent admission:** checks registered identity and active status.
- **Request quality:** applies minimum-signal and rate controls before retrieval or generation.
- **Cache reuse:** returns exact cached answers and reuses versioned retrieved text chunks.
- **Source alignment:** checks generated text against retrieved source material using deterministic word-pattern overlap thresholds.
- **Usage accounting:** applies per-agent request spending rules and records usage.
- **Audit history:** records release and hold decisions in a SQLite hash-chained log.

## Governed request flow

1. Confirm the agent is registered and active.
2. Check the operator restriction state.
3. Evaluate query signal and rate limits.
4. Check the exact-answer cache.
5. Reuse cached retrieval results or retrieve source documents.
6. Apply usage accounting before generation.
7. Evaluate the generated answer against retrieved text.
8. Record the decision and its reason in the audit chain.

A failed gate returns a hold with a reason. An exact-answer cache hit returns the saved answer without another retrieval or generation request.

## Source-alignment method

The governor uses deterministic lexical overlap rules. For answers without quotation marks, at least 35% of three-word sequences must appear in retrieved text. For quoted passages, at least 90% of five-word sequences in each quoted section must appear in retrieved text. The fixed refusal sentence is handled as a defined exception.

This method provides a repeatable source-overlap check. The configured thresholds and lexical method are part of the evaluation record.

## Cache and audit behavior

The system maintains separate caches for generated answers and retrieved text chunks. Cache keys use the agent ID, normalized question, and adapter version. Adapters should report a new version when source documents change.

Exact-answer cache hits return the saved answer without charging the agent's balance. Retrieval-cache hits reuse saved chunks while the request follows the normal generation and accounting path.

For each governed decision, the audit log records the request ID, agent ID, release or hold decision, decision details, timestamp, and hash-chain values. Cache keys and cached content are stored separately.

## Decision table

```text
CHECK                 CONTINUE / RESULT                  HOLD
identity              registered + active                identity
operator restriction  unrestricted                       operator_restriction
query signal          noise gate passes                   noise_gate
rate                  fewer than 3 in 300 seconds          loop_gate
exact-answer cache    miss -> continue; hit -> return     n/a
retrieval cache       hit -> reuse; miss -> retrieve       retrieval_error
spend                 deduct 1 before generation           precharged_spend
generation            answer generated                    generation_error
source match          overlap threshold passes             citation_check
audit                 decision added to hash chain        n/a
```

## Deployment profile

The implementation uses a local SQLite database and is suited to single-node deployments, internal tools, and controlled agent workflows. It provides a focused admission, caching, accounting, source-alignment, and audit layer that integrates with an existing retrieval and generation pipeline.

## Example flow

A request passes identity, query, and rate checks, then uses a matching cached result or retrieves source text and proceeds to generation. The answer is released when it meets the configured source-overlap rules; otherwise the caller receives a hold reason. Every decision is recorded in the audit log.

## License

MIT.

## Integration with the AI Reliability & Operations Framework

**System role:** Evidence retrieval and grounding.

Provides retrieval, source-alignment checks, cache handling, usage accounting, and auditable release or hold decisions.

**Connection contract:** A Python or authenticated HTTP adapter submits the query and source context and returns retrieved evidence, decision status, and audit reference.

The central integration guide and module inventory are maintained in the [AI Reliability & Operations Framework](https://github.com/Slangy0-AFK/AI-Reliability-Operations-Framework). Each repository retains its own source, version history, and release process.

**Runtime handoff:** The coordinator calls the governor with the request, retrieved source context, and trace ID. The adapter returns the release or hold decision, evidence references, and audit record reference.
