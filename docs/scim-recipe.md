# Run a SCIM lifecycle in a test tenant

Use the SCIM 2.0 base URL of a dedicated test tenant. The driver adds
`/Users` to that URL. The service must support `POST /Users` and `GET`,
`PATCH`, and `DELETE` on individual users. The test account must have
permission to perform those operations. Use a Bearer token supplied through
`IAM_CHAOS_SCIM_TOKEN` if the server requires one.

```bash
iam-chaos run-scim examples/scenarios/scim-lifecycle.yaml \
  --base-url https://scim.example.test/scim/v2 \
  --output-dir output/iam-chaos-scim
```

HTTPS is required for remote targets. HTTP is accepted for literal loopback
addresses such as `127.0.0.1` for local tests. The default socket timeout is
10 seconds and can be set with `--timeout`. The driver sends requests
sequentially and follows neither redirects nor retries.

Each selected identity must go through `create → update → disable → delete`
once. The driver checks the full plan before making requests. YAML step
times determine logical order and do not pause the run. Mutation scenarios
can run with the offline command.

## What the driver verifies

The driver uses the generated identity's formatted name as the initial
`displayName`. It creates a unique synthetic `externalId` and `userName` for
each identity in a run. Fields such as groups, roles, and credentials are
outside the scope of this driver.

| Action | Write | Expected read-back |
| --- | --- | --- |
| `create` | `POST /Users` with `active: true` | `GET /Users/{id}` returns the new user with `active: true` and the assigned attributes. |
| `update` | `PATCH` replaces `displayName` | The user is still active and its name ends with ` (updated)`. |
| `disable` | `PATCH` replaces `active` with `false` | The user is disabled and the updated attributes remain. |
| `delete` | `DELETE /Users/{id}` | A fresh `GET` returns `404`. |

The driver uses the ID from the create response, or finds it in `Location`
when the header points to a user in the configured collection. The read-back
must identify a SCIM User with that ID and the synthetic `externalId`.
The driver stops if a second create returns an ID already used during the
run. Attribute names are matched without regard to case,
while the selected attribute values are compared exactly. The table follows
the [SCIM protocol](https://www.rfc-editor.org/rfc/rfc7644.html) and uses the
[core User schema](https://www.rfc-editor.org/rfc/rfc7643.html).

## Check duplicate create with a target profile

Pass `--capabilities` to check a repeated create for each synthetic user. The
driver checks the profile before sending requests. Runs without a profile
perform the four lifecycle operations above.

```bash
iam-chaos run-scim examples/scenarios/scim-lifecycle.yaml \
  --base-url https://scim.example.test/scim/v2 \
  --capabilities examples/scim-capabilities/reject-duplicate.yaml
```

The [conflict example](../examples/scim-capabilities/reject-duplicate.yaml)
accepts a `409`. The [idempotent example](../examples/scim-capabilities/idempotent-duplicate.yaml)
accepts a `200` with the original user unchanged. A profile can allow both
outcomes.

```yaml
version: 1
name: recipe
duplicate_create:
  conflict: [409, 412]
  idempotent: [200]
```

Declare one or both outcomes. `conflict` can list `409`, `412`, or both.
`idempotent` accepts `200`. SCIM 2.0 specifies `409` for a duplicate username.
Choose `412` or `200` only for a target that deliberately uses that response.
[RFC 7644, section 3.3](https://www.rfc-editor.org/rfc/rfc7644.html#section-3.3)

The target must support a filtered user lookup by `userName` and return a
SCIM `ListResponse` with `totalResults`, the user ID, username, and external
ID. The lookup matches the synthetic username without regard to case,
while the separate read uses exact comparisons for the checked attributes.
The driver checks the filtered result before and after the repeated POST.
This confirms uniqueness for the requested username. A service that creates
an account under a different username can escape this lookup if its response
gives no indication of the new account.

The check passes only if the response matches the profile, the original
user keeps the same ID and checked attributes, and the lookup still finds
exactly one user. A `200` with both a body ID and a `Location` must identify
the same user in both places. Any checked attributes sent in that response
must agree with the read-back. A `409` response body, when present, must
be a JSON object. If it specifies a SCIM `scimType`, it must be
`uniqueness`. A `409` without a type and a `412` use the profile's status
rule and the same read-back checks. A `201` on the repeated POST is an
unexpected creation.

The `capabilities` entry in `report.json` includes the profile version
and a SHA-256 fingerprint. The profile label stays in the source file.
Each `duplicate_create` operation records `accepted_outcomes`, `actual_outcome`,
whether a POST was attempted, and the lookup statuses and counts. A provider
returning `200` with a changed state or an extra matching account gets
`actual_outcome: not_verified`. Candidates in `remaining_resources` include
extra accounts that match the synthetic external ID and IDs reported by an
unexpected `201`. Verify ownership before removing any candidate.

## Read the report

`report.json` uses the schema `iam-chaos.scim-report/v1`. Each attempted
operation records the expected and observed state and selected fields, write
and read HTTP statuses, and any observed differences. If no state was read,
`actual` is null and `differences` is empty. The `write_error` and
`read_error` fields distinguish failures of the two requests. Each operation
also records the canonical identity ID and virtual time. The report omits
raw HTTP bodies and authorization headers, and masks the configured token
in scenario metadata and user values returned by the service.

The run stops at the first failed check. Look at `remaining_resources` for
created user IDs whose removal was not confirmed. A successful DELETE
followed by a `404` confirms removal. An earlier `404` leaves the ID in the
inventory. `verified` indicates whether the last read confirmed ownership.
Verify ownership in the test tenant before removing any remaining account.
If a create response failed before the driver received an ID, use the expected
synthetic `externalId` in the failed operation to investigate the result.

If report publication fails after the run, the CLI emits the current run ID
and known recovery details on stderr. A previous report may still be present
at the output path.

| Exit code | Meaning |
| --- | --- |
| `0` | Every write and read-back check passed. |
| `1` | The response outcome, read-back state, or attributes differed from the expectation. |
| `2` | The scenario or CLI configuration was invalid. |
| `3` | A transport, protocol, ownership, or report-writing error prevented verification. |

The automated integration tests use a local HTTP server to verify the driver
and report without an external account.
