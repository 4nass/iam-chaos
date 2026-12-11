# ADR-0010: Separate the CLI internals from the public Python library

- Status: Accepted
- Date: 2026-08-20
- Decision owners: IAMChaos maintainers

## Context

IAMChaos has two supported interfaces.

1. The main interface is a command-line tool driven by YAML scenario files.
2. Teams can import IAMChaos as a Python library in their pytest suites.

The current repository still contains the first-generation identity generator
and CLI. Its folders are implementation details and are not a stable Python
API. The public library exposes the scenario engine. The legacy generator and
converter remain repository commands with their own modules.

## Decision

We reserve the following public names:

| Concern | Name |
| --- | --- |
| GitHub repository | `iam-chaos` |
| PyPI distribution | `iam-chaos` |
| CLI command | `iam-chaos` |
| Python import namespace | `iam_chaos` |
| Product and README title | `IAMChaos` |

The installed `iam-chaos` command calls the internal `scenario_cli` module.
Python callers import the public library from `iam_chaos`.

```python
from iam_chaos import ScenarioEngine
from iam_chaos.mutators import UnicodeMutator
```

The CLI and Python library use the same scenario engine. See the
[Python library example](../README.md#python-library-api).

## Consequences

### Positive

- Users get one stable CLI name: `iam-chaos`.
- Python callers use the public import namespace `iam_chaos`.
- CLI refactoring can continue without accidentally promising a public API.
- The public API can be designed around the scenario engine rather than the
  legacy identity generator modules.

### Trade-off

- The library API is intentionally small and experimental at this stage.
- The CLI and the library have an explicit integration boundary.

## Rejected alternatives

### Move the current CLI under `iam_chaos`

Rejected for now. This would expose an unfinished package structure and make
internal CLI modules appear to be supported library APIs.

### Use `iamchaos` as the Python import name

Rejected. The public import namespace is intentionally the underscore form
`iam_chaos`, matching normal Python package naming while the distribution and
CLI keep the hyphenated name `iam-chaos`.
