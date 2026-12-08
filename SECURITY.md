# Security Policy

## Reporting a vulnerability

Please do not open public GitHub issues for security vulnerabilities.

Report vulnerabilities privately through GitHub's private vulnerability reporting for this repository (Settings -> Security -> private vulnerability reporting). Do not open a public issue, and do not use the general contact address for security reports.

## Scope

Components covered by this policy:

1. Coordinator API and services (`coordinator/`).
2. Worker pipeline (`worker/`).
3. Worker supervision (`supervisor/`).
4. Deployment and commissioning (`deploy/`, `cli/`).

## Out of scope

1. The dev/test environment itself; findings there are handled through
   ordinary issues.
2. Third-party services and dependencies — report those upstream.
