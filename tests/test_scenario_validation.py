"""Behavior of the public YAML v1 loader and CLI."""

import sys

import pytest

from iam_chaos.spec import ScenarioSpecError, load_scenario
from scenario_cli import main


def test_unknown_step_field_reports_its_path():
    yaml_text = """
version: 1
seed: 42
identities: {count: 1}
steps:
  - action: create
    mutatons: [invalid_email]
"""

    with pytest.raises(ScenarioSpecError, match=r"steps\[0\]\.mutatons: unknown field"):
        load_scenario(yaml_text)


@pytest.mark.parametrize(
    ("updates", "path"),
    [
        ({"version": True}, "version"),
        ({"seed": True}, "seed"),
        ({"name": ""}, "name"),
        ({"identities": {"count": 0}}, "identities.count"),
        ({"identities": {"count": 1, "groups": "engineering"}}, "identities.groups"),
        ({"identities": {"count": 1, "roles": ["user", 3]}}, "identities.roles[1]"),
        ({"identities": {"count": 1, "credential_profile": "unset"}}, "identities.credential_profile"),
        ({"steps": []}, "steps"),
        ({"steps": [{"action": "restore"}]}, "steps[0].action"),
        ({"steps": [{"action": "create", "at": ".inf"}]}, "steps[0].at"),
        ({"steps": [{"action": "create", "at": float("nan")}]}, "steps[0].at"),
        ({"steps": [{"action": "create", "identities": [True]}]}, "steps[0].identities[0]"),
        ({"steps": [{"action": "create", "identities": [1]}]}, "steps[0].identities[0]"),
        ({"steps": [{"action": "create", "identities": [0, 0]}]}, "steps[0].identities[1]"),
        ({"steps": [{"action": "create", "mutations": {}}]}, "steps[0].mutations"),
        ({"steps": [{"id": "create", "action": "create"}, {"id": "create", "action": "update"}]}, "steps[1].id"),
        ({"steps": [{"action": "create", "at": "1s"}, {"action": "update", "at": "500ms"}]}, "steps[1].at"),
    ],
)
def test_invalid_scenario_fields_report_their_path(updates, path):
    scenario = {
        "version": 1, "seed": 42, "identities": {"count": 1},
        "steps": [{"action": "create"}], **updates,
    }

    with pytest.raises(ScenarioSpecError) as exc:
        load_scenario(scenario)

    assert str(exc.value).startswith(f"{path}: ")


@pytest.mark.parametrize(
    ("mutations", "path"),
    [
        (["unknown_mutation"], "[0].type"),
        ([{"type": "unicode", "params": []}], "[0].params"),
        ([{"type": "unicode", "params": {"form": "nfkc"}}], "[0].params.form"),
        ([{"type": "unicode", "form": "nfc", "params": {"form": "nfd"}}], "[0].form"),
        ([{"type": "username_collision", "target_index": 1}], "[0].target_index"),
        ([{"type": "invalid_email", "index": -1}], "[0].index"),
        ([{"type": "invalid_email", "value": False}], "[0].value"),
        ([{"type": "missing_required_field", "field": "usernmae"}], "[0].field"),
        ([{"type": "missing_required_field", "field": "metadata"}], "[0].field"),
        ([{"type": "out_of_order", "params": {"delay": "1s"}}], "[0].params.delay"),
        (["event_replay", "event_replay"], "[1]"),
    ],
)
def test_invalid_mutation_parameters_report_their_path(mutations, path):
    scenario = {
        "version": 1, "seed": 42, "identities": {"count": 1},
        "steps": [{"action": "create", "mutations": mutations}],
    }

    with pytest.raises(ScenarioSpecError) as exc:
        load_scenario(scenario)

    assert str(exc.value).startswith(f"steps[0].mutations{path}: ")


def test_duplicate_yaml_key_reports_file_and_line(tmp_path):
    scenario = tmp_path / "duplicate.yaml"
    scenario.write_text(
        "version: 1\nseed: 42\nidentities: {count: 1}\n"
        "steps:\n  - action: create\n    action: delete\n",
        encoding="utf-8",
    )

    with pytest.raises(ScenarioSpecError) as exc:
        load_scenario(scenario)

    message = str(exc.value)
    assert str(scenario) in message
    assert "line 6, column 5" in message
    assert "duplicate key 'action'" in message


def test_cli_validates_a_scenario_without_running_it(tmp_path, capsys):
    scenario = tmp_path / "scenario.yaml"
    scenario.write_text(
        "version: 1\nseed: 42\nidentities: {count: 1}\nsteps: [{action: create}]\n",
        encoding="utf-8",
    )

    assert main(["validate", str(scenario)]) == 0
    assert "Valid scenario (YAML v1)" in capsys.readouterr().out


def test_cli_rejects_bad_yaml_before_creating_artifacts(tmp_path, capsys):
    scenario = tmp_path / "scenario.yaml"
    scenario.write_text(
        "version: 1\nseed: 42\nidentities: {count: 1}\n"
        "steps: [{action: create, mutations: [unknown_mutation]}]\n",
        encoding="utf-8",
    )
    output = tmp_path / "results"

    with pytest.raises(SystemExit) as exc:
        main(["run", str(scenario), "--output-dir", str(output), "--allow-failures"])

    error = capsys.readouterr().err
    assert exc.value.code == 2
    assert f"{scenario}: steps[0].mutations[0].type: unknown mutation" in error
    assert "Traceback" not in error
    assert not output.exists()


def test_cli_reports_missing_scenario_as_input_error(tmp_path, capsys):
    missing = tmp_path / "missing.yaml"

    with pytest.raises(SystemExit) as exc:
        main(["validate", str(missing)])

    error = capsys.readouterr().err
    assert exc.value.code == 2
    assert f"{missing}: cannot read scenario" in error
    assert "Traceback" not in error


@pytest.mark.parametrize(
    ("seed", "mutation", "path"),
    [
        (r'"\uD800"', "", "seed"),
        ("42", r', mutations: [{type: invalid_email, value: "\uD800"}]', "steps[0].mutations[0].value"),
    ],
)
def test_yaml_rejects_text_that_cannot_be_written_as_utf8(seed, mutation, path):
    scenario = (
        f"version: 1\nseed: {seed}\nidentities: {{count: 1}}\n"
        f"steps: [{{action: create{mutation}}}]\n"
    )

    with pytest.raises(ScenarioSpecError) as exc:
        load_scenario(scenario)

    assert str(exc.value) == f"{path}: expected valid UTF-8 text"


def test_cli_rejects_blank_seed_override(tmp_path, capsys):
    scenario = tmp_path / "scenario.yaml"
    scenario.write_text(
        "version: 1\nseed: 42\nidentities: {count: 1}\nsteps: [{action: create}]\n",
        encoding="utf-8",
    )
    output = tmp_path / "output"

    with pytest.raises(SystemExit) as exc:
        main(["run", str(scenario), "--seed", " ", "--output-dir", str(output)])

    assert exc.value.code == 2
    assert "seed: expected an integer or a non-empty string" in capsys.readouterr().err
    assert not output.exists()


def test_email_mutation_cannot_skip_slots_after_removing_emails():
    scenario = """
version: 1
seed: 42
identities: {count: 1}
steps:
  - action: create
    mutations:
      - {type: missing_required_field, field: emails}
      - {type: invalid_email, params: {index: 1}}
"""

    with pytest.raises(ScenarioSpecError) as exc:
        load_scenario(scenario)

    assert str(exc.value).startswith("steps[0].mutations[1].params.index: ")


def test_yaml_rejects_integer_seed_beyond_the_python_serialization_limit():
    limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    if not limit:
        pytest.skip("Python does not limit integer-to-decimal serialization")
    scenario = (
        f"version: 1\nseed: 0x1{'0' * limit}\nidentities: {{count: 1}}\n"
        "steps: [{action: create}]\n"
    )

    with pytest.raises(ScenarioSpecError, match="seed: integer is too large to serialize"):
        load_scenario(scenario)
