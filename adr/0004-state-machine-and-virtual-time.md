# ADR-0004: Model identity lifecycle with a state machine and a virtual clock

- Status: Accepted
- Date: 2026-08-19

## Context

Identity mutations can happen at any point in the lifecycle. A valid user can later receive an invalid email update. A delete event can arrive before a create event. A disable event can be delivered twice.

A simple linear pipeline cannot express these cases well.

## Decision

The engine will use an identity state machine.

The state machine evaluates lifecycle events. The offline runner computes the
expected state in logical order and the actual state in delivery order.

YAML v1 supports the actions `create`, `update`, `disable`, `enable`, and
`delete`. The implemented states are `ACTIVE`, `DISABLED`, and `DELETED`.
See the [YAML v1 event reference](../docs/scenario-yaml-v1.md#steps-and-events).

Rejected events stay in the report and leave the identity's state unchanged.
If no identity exists at the time of evaluation, the state is `null`.

## Event envelope design

The original design proposed the fields below. For the current JSON fields,
see the [artifact reference](../docs/scenario-yaml-v1.md#json-artifacts).

~~~text
event_id
aggregate_id
sequence
type
payload
occurred_at
logical_time_ms
delivery_plan
applied_mutations[]
~~~

## Virtual time

The engine will use a virtual clock for offline tests and controlled test environments.

In this YAML v1 fragment, `at` gives the elapsed time from the start.

~~~yaml
steps:
  - action: create
    at: 0s
  - action: disable
    at: 5s
  - action: enable
    at: 15m
~~~

The virtual clock also supports the design for future tests of expiration,
retry windows, session locks, and inactivity policies.

For real SaaS targets, the tool will record the planned logical time and the actual wall-clock time. Real execution is not assumed to be perfectly deterministic.

## Consequences

Positive consequences:

- Lifecycle and mutation timing are explicit.
- Out-of-order and replay tests are first-class scenarios.
- Expected state is independent from the target IAM response.
- A future runner can use virtual time to test expiration and retry windows.

Costs:

- The engine needs a formal transition model.
- Invalid transitions need explicit test semantics.
- Real-world execution timing must be reported separately from logical timing.
