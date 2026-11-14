# Changelog

All notable changes to this project are documented here. This project follows
Semantic Versioning.

## [Unreleased]

### Changed

- Refreshed the project documentation to align with the current server surface,
  health endpoints, metrics protections, and operational guidance.
- Versioned answer and retrieval cache entries against the current document
  collection, and made generation failures refund prepaid budget.
- Tightened citation screening for unsupported clauses, numbers, negation, and
  prose surrounding quotations; the check remains a lexical heuristic rather
  than a factual entailment proof.

### Added

- Operator-protected audit checkpoint export and verification endpoints for
  externally retained chain heads.
- Adversarial citation cases and a documented production storage adapter
  contract, while keeping SQLite as the single-instance deployment backend.

## [0.1.0] - 2026-10-11

### Added

- Initial Python package metadata and tag-triggered PyPI publishing workflow.
- CI secret, filesystem, dependency, and Python security checks.
- `/healthz` and `/readyz` endpoints, structured request logging, and optional
  server-side Sentry reporting.
- Bearer-token-protected Prometheus metrics endpoint and scrape configuration
  example.
- Staging-only k6 smoke/load script and Docker image-tag rollback guidance.
