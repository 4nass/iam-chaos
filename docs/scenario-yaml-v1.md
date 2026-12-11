# Scenario YAML v1

A scenario is one UTF-8 YAML document. It defines a synthetic identity set and
the lifecycle events to simulate.

```bash
iam-chaos validate examples/scenarios/composed-mutations.yaml
iam-chaos run examples/scenarios/composed-mutations.yaml --output-dir output/composed
```

`validate` checks the file and exits without generating identities or report
files. `run` checks the file before simulating events. Both reject unknown
fields, duplicate mapping keys, and values of the wrong type. Mapping keys
must be strings. YAML merge keys (`<<`) are unsupported. Optional fields can
be omitted to use their defaults.

A valid scenario can deliberately contain an invalid event payload or an
invalid lifecycle sequence. The offline model records the rejection in the report.

## Scenario fields

| Field | Accepted value | Default |
| --- | --- | --- |
| `version` | The integer `1` | Required |
| `seed` | An integer Python can write in decimal, or a string containing a non-whitespace character | Required |
| `name` | A non-empty string | `unnamed-scenario` |
| `identities` | A mapping that configures the generated identities | Required |
| `identities.count` | A positive integer | Required |
| `identities.tenant_id` | A non-empty string | `default` |
| `identities.groups`, `identities.roles` | Lists of non-empty strings | `[]` |
| `identities.credential_profile` | `known_password`, `force_reset`, or `expired` | `known_password` |
| `steps` | A non-empty list of step mappings | Required |

Identity indices range from zero to `identities.count - 1`. Text fields must
be representable in UTF-8. Quote values such as `"001"` or `"true"` when they
must stay strings in YAML. The `--seed` flag overrides the seed for a run and
interprets integer arguments such as `001` as integers.

## Steps and events

| Field | Accepted value | Default |
| --- | --- | --- |
| `id` | A unique, non-empty string | `step-<position>` with a zero-based position |
| `action` | `create`, `update`, `enable`, `disable`, or `delete` | Required |
| `at` | A finite, non-negative time in seconds or a duration such as `500ms`, `2.5s`, `1m`, or `1h` | `0` seconds |
| `identities` | `all`, or a non-empty list of distinct identity indices | `all` |
| `mutations` | A list of mutation names or mappings | `[]` |

Step times must stay equal or increase. Steps with the same time keep their
listed logical order. Each step emits one original event per selected
identity, in selection order. `all` selects identities in ascending index
order.

- `create` creates an active identity. A valid create for an existing identity
  with the same normalized username is idempotent and keeps the existing state.
- `update` applies an update to an existing active or disabled identity and
  keeps its lifecycle state.
- `disable` moves an identity to `DISABLED`. `enable` moves it to `ACTIVE`.
- `delete` moves an identity to `DELETED`. A later `create` can recreate it.

The offline model checks the payload for `create` and `update`. These actions
require `id`, `external_id`, `username`, `emails`, and `name`. An update with a
valid payload delivered before its create produces `identity_not_found`.

## Mutations

A bare name uses the defaults, as in `mutations: [event_replay]`. Use a
mapping with `type` to configure a mutation. Parameters can follow `type`
directly or appear under `params`. Each parameter can be declared once per
mutation.

| Type | Parameters | Effect |
| --- | --- | --- |
| `unicode_nfc_nfd` (alias `unicode`) | `form` is `NFC` or `NFD`, case-insensitive. Default `NFD`. | Normalize username and name fields that are present. |
| `username_collision` | `target_index` is an identity index. Default is the preceding index, with a minimum of zero. | Copy the target identity's original generated username. The offline model checks whether another existing identity owns its normalized form. |
| `invalid_email` | `value` is a string, default `invalid-email`. `index` selects an existing email or the next slot, default zero. | Replace an email value or append one email. Indices cannot skip slots. |
| `missing_required_field` | `field` is a top-level canonical field, other than `metadata`, or one of `name.given_name`, `name.family_name`, and `name.formatted`. Default `username`. | Remove the field from the payload. For example, removing `username` makes a create or update fail payload validation. |
| `event_replay` | None | Emit one replay with a separate event ID and a `replayed_from` reference. |
| `out_of_order` | None | Try to deliver the event before its previous original event for the same identity, if one exists. |

Each event starts from its identity's original generated payload. Payload
mutations run in listed order. A later mutation can overwrite or reintroduce
a field. Delivery mutations apply after the payload is built and can appear
once each per step.

Generated identities start with one email at index zero. After a mutation
removes `emails`, the next email must be appended at index zero.

The engine reorders original events before inserting replays. Each replay
is delivered immediately after its original, with the same logical sequence
and virtual time. In the report summary, `out_of_order_events` counts events
marked with that mutation, including replays that inherit it.
`reordered_events` counts the reorders actually applied to original events
with a predecessor. Marking an identity's first event leaves its position
unchanged.

In [composed-mutations.yaml](../examples/scenarios/composed-mutations.yaml), one
update removes the username, normalizes the remaining name fields, and
replaces the email. The replay carries the same mutated payload. Both updates
are rejected for the missing username and leave the identity `ACTIVE`. All
three assertions pass.

## Expected and actual results

The engine computes `expected` by simulating the mutated events in logical
order. It computes `actual` by simulating them in delivery order, with any
replays or reordering. A replay of an accepted event is expected to be
idempotent. A replay of a rejected event is expected to repeat the rejection.

A rejected payload reports the state the event leaves unchanged. In each
simulation, this state is `null` if the identity does not exist when that
event is evaluated. Two rejections with the same outcome can still differ
in their resulting state.

An assertion passes when the expected and actual `outcome` and
`state_after` agree. A deliberate rejection such as `invalid_payload` can
therefore pass. Reordered delivery can change the outcome and fail the
assertion. YAML v1 derives the expectations from the offline model. A
per-step `expected` field is invalid.

## JSON artifacts

A completed run writes three files under `--output-dir`, which defaults to
`output/iam-chaos`.

- `payloads.json` contains the original generated identities.
- `events.json` contains events in delivery order, including their mutated
  payloads and expected and actual transitions. Use `logical_sequence` to
  find an event's original position and `delivery_sequence` to find its
  delivery position. Both start at 1. A replay has a new `event_id` and points to
  its original through `replayed_from`.
- `report.json` uses the schema `iam-chaos.report/v1` and includes the
  scenario, identities, events, summary, and per-event assertions.

The [lifecycle edge-case example](../examples/scenarios/iam-lifecycle-edge-cases.yaml)
delivers an update ahead of its create. The report records `accepted` in
logical order and `identity_not_found` in delivery order. Search
`report.json` for an assertion with `"passed": false` to see both outcomes.

## Exit codes and errors

| Exit code | Meaning |
| --- | --- |
| `0` | Validation passed or all assertions passed. A completed run with `--allow-failures` also returns 0. |
| `1` | A run completed with at least one assertion mismatch and `--allow-failures` was absent. The JSON files are still written. |
| `2` | The CLI arguments or scenario input are invalid. Input errors stop the run before it writes artifacts. |

`--allow-failures` only changes the exit status for assertion mismatches.
Errors in a scenario file name the file and show a field path for schema
errors or a line and column for YAML errors when available. For example:

```text
iam-chaos: error: bad.yaml: steps[1].mutations[0].params.form: expected NFC or NFD
```

Python callers can catch `ScenarioSpecError` from `iam_chaos.spec` when loading
an invalid scenario with `load_scenario` or running it with `ScenarioEngine`.
