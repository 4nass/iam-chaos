# ADR-0003: Make generation deterministic and traceable

- Status: Accepted
- Date: 2026-08-19

## Context

The original exporter uses shared mutable state and random values from several
processes. This makes a failing test harder to reproduce.

An IAM test tool must produce the same identity, event, and schedule when it receives the same scenario, seed, and version.

## Decision

Generation will be based on pure inputs:

~~~text
identity = f(scenario_id, scenario_version, seed, identity_index)
event = f(scenario_id, scenario_version, seed, identity_id, sequence)
~~~

The scenario generator must produce the same identities regardless of process
order, global random state, or the order in which identities are generated.

## Deterministic identifiers

The offline engine uses UUIDv5. An identity ID derives from the effective seed
and its zero-based index. An original event ID derives from the effective
seed, step position, and identity index. A replay has a separate ID derived
from the effective seed, the original's logical sequence, and the identity
index. Scenarios that share a seed can produce the same identity IDs.

The effective seed comes from the scenario or a run override.
See the [YAML v1 seed and event fields](../docs/scenario-yaml-v1.md#scenario-fields).

The original decision allowed deterministic ULIDs for future time-sortable
IDs using these inputs.

- timestamp: fixed epoch plus logical time;
- entropy: deterministic bytes derived from scenario, seed, and index.

## Seed hash

The offline report includes the effective seed and a hash of its UTF-8 text
form. Each generated identity keeps the same hash and its own index.

~~~text
seed_hash = SHA-256(UTF-8(str(effective_seed)))
~~~

## Parallel execution

Identity generation may run in parallel because each identity is a pure function of its inputs.

HTTP execution may also run in parallel, but events for the same identity must remain ordered. The scheduler will use one ordered queue per identity or aggregate.

## Consequences

Positive consequences:

- A failing identity can be regenerated exactly.
- Parallel generation does not change the result.
- Test artifacts can be compared between runs.
- Dataset provenance is visible in reports.

Costs:

- The implementation must control all sources of randomness.
- Faker instances must be seeded independently.
- The logical clock and event scheduler become part of the deterministic input.
