# IAMChaos

IAMChaos is a Python tool for IAM and CIAM acceptance testing. The offline
runner generates synthetic identities and simulates lifecycle events, invalid
payloads, and delivery faults without needing IAM credentials. See the
[architecture roadmap](adr/0009-phased-implementation-roadmap.md) for planned
target integrations.

## Features

- Generate synthetic IAM identities deterministically from a seed and an index.
- Run versioned YAML scenarios with identity lifecycle events and virtual time.
- Exercise Unicode, duplicate usernames, invalid values, and delivery order.
- Export payloads, events, and expected/actual assertions as JSON.

## Installation

From the repository root, install IAMChaos in an active Python virtual
environment. CI uses Python 3.11.

```bash
python -m pip install .
```

## Running the tests

Use Python 3.11, the version used by CI. From the repository root on Linux or
WSL, create a fresh virtual environment and install the locked test dependencies:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-test.txt
python -m pytest -q
```

If you use uv to manage Python, create the environment with
`uv venv --python 3.11 --seed .venv`.

The suite covers the offline scenario engine and the legacy generator and file
conversions. It runs without credentials or external IAM services.

Update the lockfile after editing `requirements-test.in`:

```bash
uv pip compile --universal --python-version 3.11 requirements-test.in -o requirements-test.txt
```

GitHub Actions runs the full suite on pull requests to `main` and on pushes to
`main`. A separate job installs the package into a clean environment and
checks the `iam-chaos` command and the `iam_chaos` Python import from outside
the checkout.

## Run a scenario

Use the composed scenario to try both validation and execution.

```bash
iam-chaos validate examples/scenarios/composed-mutations.yaml
iam-chaos run examples/scenarios/composed-mutations.yaml --output-dir output/composed
```

The two rejected updates in this example are expected, so all three
assertions pass. The lifecycle edge-case example shows an intentional mismatch
caused by delivery order.

```bash
iam-chaos run examples/scenarios/iam-lifecycle-edge-cases.yaml --output-dir output/iam-chaos --allow-failures
```

Each run writes `payloads.json`, `events.json`, and `report.json`. The edge-case
example records one mismatch. `--allow-failures` returns exit code 0 for that
completed run while keeping the mismatch in the report. See the [YAML v1
reference](docs/scenario-yaml-v1.md) for the input fields, report fields, and
exit codes.

## Run a SCIM test lifecycle

`iam-chaos run-scim` executes a synthetic user's create, update, disable, and
delete operations against a SCIM 2.0 test tenant. The report compares the
expected state with a separate read after each operation. See the [SCIM test
guide](docs/scim-recipe.md) and [example scenario](examples/scenarios/scim-lifecycle.yaml).

Use `--capabilities` to add a duplicate-create check. The
[target profile](docs/scim-recipe.md#check-duplicate-create-with-a-target-profile)
declares which responses count as an acceptable outcome. The driver verifies
that a single user matches the synthetic username and keeps its original
state and ID.

## Python library API

The `iam-chaos` distribution also provides the `iam_chaos` Python library.
This pytest example uses `ScenarioEngine` directly.

```python
from pathlib import Path

from iam_chaos import ScenarioEngine


def test_composed_mutations():
    scenario = Path("examples/scenarios/composed-mutations.yaml")
    report = ScenarioEngine().run(scenario)
    assert report.summary["failed"] == 0, report.assertions
```

## Legacy identity exporter

The repository also includes a standalone generator for French synthetic
identities and a converter for CSV, JSON, Excel, and Parquet. Run these commands
from the repository root:

```bash
python -m pip install -r requirements.txt
mkdir -p output
python -m cli.generate_identities 10 --output-file output/identities --output-format csv
python -m cli.convert_files csv-to-excel output/identities.csv output/identities.xlsx
```

Use `--help` for available formats, column mapping, and worker options.

## License

This project is licensed under the Apache License, Version 2.0.
