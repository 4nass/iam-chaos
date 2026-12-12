# ADR-0009: Deliver the system in four implementation milestones

- Status: Accepted
- Date: 2026-08-19

## Context

The project started as a prototype. Building generation, scenario execution,
and live integrations in one rewrite would create risk.

The project needs an incremental path that creates useful value early.

## Current offline implementation

- The canonical identity model uses Python dataclasses. The runner generates
  identities deterministically and uses a virtual clock for lifecycle events.
- The [YAML v1 contract](../docs/scenario-yaml-v1.md) supports payload mutations,
  replay, and out-of-order delivery. The CLI exports JSON and the Python
  library provides the same offline engine.
- GitHub Actions runs the test suite and checks the installed package.

The [SCIM test driver](../docs/scim-recipe.md) runs a synthetic user lifecycle
and verifies the state after each write. Provider-specific exporters,
additional live drivers, target capabilities, and extra report formats are
planned.

## Decision

The original roadmap defined four milestones. The lists below describe
the design for each milestone.

## Milestone 1: Core engine and offline reports

- Pydantic canonical identity model;
- deterministic seed and identity IDs;
- provenance metadata;
- virtual clock;
- identity state machine;
- first five mutators;
- YAML scenario loader;
- offline SCIM JSON exporter;
- offline Keycloak JSON exporter;
- JSON and JUnit reports.

## Milestone 2: Dynamic lifecycle and event stream

- create, update, disable, restore, and delete events;
- event dependencies and sequence numbers;
- duplicate and out-of-order delivery;
- replay and delay support;
- expected-state assertions;
- generic asynchronous SCIM driver.

## Milestone 3: Local target execution

- Keycloak Admin REST adapter;
- capability profile for the selected Keycloak version;
- read-back state comparison;
- retry and timeout policies;
- HTML report;
- CI exit codes and command-line integration.

## Milestone 4: Cloud connectors

- Microsoft Graph / Entra ID;
- Okta Management API;
- AWS Cognito;
- rate-limit handling;
- cleanup and run isolation;
- provider-specific capability profiles.

## Consequences

Positive consequences:

- The first milestone is useful without external credentials.
- Each milestone can be validated independently.
- Local Keycloak and SCIM provide realistic integration coverage.
- Cloud-specific complexity is delayed until the core model is stable.

Costs:

- Some features will initially be offline-only.
- The canonical model and report schema must remain backward compatible.
- Cloud connectors will require separate credentials, cleanup, and integration tests.
