# Accessibility

## Current state

1. The pipeline is operated through its CLI and coordinator API
   (`docs/reference/coordinator-api.md`); use cases are described in
   `docs/explanation/use-cases.md`.
2. There is no shipped user-facing web interface in v0.1. A web UX is being
   specified; when it lands, this document is the place its accessibility
   posture is recorded.

## Reporting accessibility problems

Open a GitHub issue describing the barrier, with reproduction steps and the
component involved (CLI output, API response, or web UX once one ships).

## Targets

v0.1 ships a CLI and the coordinator API only; there is no web UX. When a web UX ships, it will target WCAG 2.1 AA, with conformance recorded per release.
