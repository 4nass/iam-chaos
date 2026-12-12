"""Exercise the CLI against a local HTTP server implementing the SCIM lifecycle."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from scenario_cli import main


SCENARIO = Path(__file__).resolve().parents[1] / "examples/scenarios/scim-lifecycle.yaml"
USERS = "/scim/v2/Users"
USER = USERS + "/recipe-user"
USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"


@pytest.fixture
def scim_server(monkeypatch):
    monkeypatch.delenv("IAM_CHAOS_SCIM_TOKEN", raising=False)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, document=None):
            self.send_response(status)
            if document is not None:
                if self.server.uppercase_attributes:
                    document = {key.upper(): value for key, value in document.items()}
                body = json.dumps(document).encode()
                self.send_header("Content-Type", "application/scim+json")
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if document is not None:
                self.wfile.write(body)

        def request_body(self):
            return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

        def do_POST(self):
            self.server.calls.append(("POST", self.path))
            if self.server.redirect_create:
                self.send_response(303)
                self.send_header("Location", USERS + "/redirected")
                self.end_headers()
                return
            user = self.request_body()
            if (self.path != USERS or self.headers.get("Content-Type") != "application/scim+json"
                    or user.get("schemas") != [USER_SCHEMA]
                    or user.get("active") is not True):
                self.reply(400)
                return
            self.server.user = {**user, "id": "recipe-user"}
            if self.server.create_location:
                self.send_response(201)
                self.send_header("Location", self.server.create_location)
                self.end_headers()
            else:
                self.reply(201, self.server.user)

        def do_PATCH(self):
            self.server.calls.append(("PATCH", self.path))
            patch = self.request_body()
            operations = patch.get("Operations", [])
            if (self.path != USER or self.server.user is None
                    or patch.get("schemas") != ["urn:ietf:params:scim:api:messages:2.0:PatchOp"]
                    or len(operations) != 1 or operations[0]["op"] != "replace"):
                self.reply(400)
                return
            operation = operations[0]
            if operation["path"] == "displayName" and self.server.ignore_update:
                self.reply(204)
                return
            self.server.user[operation["path"]] = operation["value"]
            self.reply(204)

        def do_GET(self):
            self.server.calls.append(("GET", self.path))
            if self.server.fail_read and len(self.server.calls) > 2:
                self.reply(503)
            elif self.path != USER or self.server.user is None or self.server.hide_user:
                self.reply(404)
            elif self.server.wrong_id:
                self.reply(200, {**self.server.user, "id": "different-id"})
            elif self.server.wrong_owner:
                self.reply(200, {**self.server.user, "externalId": "another-run"})
            elif self.server.omit_schema:
                self.reply(200, {
                    key: value for key, value in self.server.user.items() if key != "schemas"
                })
            else:
                self.reply(200, self.server.user)

        def do_DELETE(self):
            self.server.calls.append(("DELETE", self.path))
            if self.path != USER or self.server.user is None:
                self.reply(404)
            else:
                if not self.server.ignore_delete:
                    self.server.user = None
                self.reply(204)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.user = None
        server.calls = []
        server.ignore_update = False
        server.ignore_delete = False
        server.wrong_owner = False
        server.redirect_create = False
        server.uppercase_attributes = False
        server.create_location = None
        server.fail_read = False
        server.omit_schema = False
        server.hide_user = False
        server.wrong_id = False
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server, f"http://127.0.0.1:{server.server_port}/scim/v2"
        finally:
            server.shutdown()
            thread.join()


def run_scim(url, output, scenario=SCENARIO):
    return main(["run-scim", str(scenario), "--base-url", url, "--output-dir", str(output)])


@pytest.mark.parametrize("uppercase_attributes", [False, True])
def test_scim_lifecycle_checks_the_resource_after_every_write(
    scim_server, tmp_path, uppercase_attributes,
):
    server, url = scim_server
    server.uppercase_attributes = uppercase_attributes

    assert run_scim(url, tmp_path) == 0

    report = json.loads((tmp_path / "report.json").read_text())
    create, update, disable, delete = report["operations"]
    assert [operation["action"] for operation in report["operations"]] == [
        "create", "update", "disable", "delete",
    ]
    assert [operation["actual"]["state"] for operation in report["operations"]] == [
        "ACTIVE", "ACTIVE", "DISABLED", "DELETED",
    ]
    assert [operation["read_status"] for operation in report["operations"]] == [200, 200, 200, 404]
    assert create["actual"]["displayName"] != update["actual"]["displayName"]
    assert all(operation["expected"] == operation["actual"] for operation in report["operations"])
    assert report["summary"] == {"passed": 4, "failed": 0}
    assert report["remaining_resources"] == []
    assert server.calls == [
        ("POST", USERS), ("GET", USER), ("PATCH", USER), ("GET", USER),
        ("PATCH", USER), ("GET", USER), ("DELETE", USER), ("GET", USER),
    ]


def test_scim_report_keeps_the_readback_mismatch_after_a_successful_patch(scim_server, tmp_path):
    server, url = scim_server
    server.ignore_update = True

    assert run_scim(url, tmp_path) == 1

    report = json.loads((tmp_path / "report.json").read_text())
    create, update = report["operations"]
    assert (update["write_status"], update["read_status"]) == (204, 200)
    assert update["differences"] == {
        "displayName": {
            "expected": create["expected"]["displayName"] + " (updated)",
            "actual": create["actual"]["displayName"],
        },
    }
    assert update["error"] is None
    assert report["remaining_resources"] == [
        {"identity_index": 0, "resource_id": "recipe-user", "verified": True},
    ]
    assert server.calls == [("POST", USERS), ("GET", USER), ("PATCH", USER), ("GET", USER)]


@pytest.mark.parametrize("absolute", [False, True])
def test_scim_reads_created_user_when_201_only_returns_location(scim_server, tmp_path, absolute):
    server, url = scim_server
    server.create_location = f"{url}/Users/recipe-user" if absolute else USER

    assert run_scim(url, tmp_path) == 0

    report = json.loads((tmp_path / "report.json").read_text())
    assert report["operations"][0]["resource_id"] == "recipe-user"
    assert report["operations"][0]["read_status"] == 200
    assert [operation["action"] for operation in report["operations"]] == [
        "create", "update", "disable", "delete",
    ]


def test_scim_rejects_creation_location_outside_users_collection(scim_server, tmp_path):
    server, url = scim_server
    server.create_location = "/scim/v2/Groups/recipe-user"

    assert run_scim(url, tmp_path) == 3

    report = json.loads((tmp_path / "report.json").read_text())
    assert report["operations"][0]["error"] == "invalid_resource_location"
    assert server.calls == [("POST", USERS)]


def test_scim_reports_unavailable_readback_without_claiming_an_observed_difference(
    scim_server, tmp_path,
):
    server, url = scim_server
    server.fail_read = True

    assert run_scim(url, tmp_path) == 3

    report = json.loads((tmp_path / "report.json").read_text())
    update = report["operations"][1]
    assert (update["write_status"], update["read_status"]) == (204, 503)
    assert update["error"] == "unexpected_read_status"
    assert update["actual"] is None
    assert update["differences"] == {}
    assert report["remaining_resources"][0]["verified"] is False
    assert server.calls == [("POST", USERS), ("GET", USER), ("PATCH", USER), ("GET", USER)]


def test_scim_keeps_created_id_when_first_readback_returns_404(scim_server, tmp_path):
    server, url = scim_server
    server.hide_user = True

    assert run_scim(url, tmp_path) == 1

    report = json.loads((tmp_path / "report.json").read_text())
    assert report["operations"][0]["actual"] == {"state": "ABSENT"}
    assert report["remaining_resources"] == [
        {"identity_index": 0, "resource_id": "recipe-user", "verified": False},
    ]
    assert server.calls == [("POST", USERS), ("GET", USER)]


def test_scim_does_not_modify_a_resource_with_a_different_external_id(scim_server, tmp_path):
    server, url = scim_server
    server.wrong_owner = True

    assert run_scim(url, tmp_path) == 3

    report = json.loads((tmp_path / "report.json").read_text())
    assert report["operations"][0]["error"] == "resource_ownership_not_verified"
    assert report["remaining_resources"][0]["verified"] is False
    assert server.calls == [("POST", USERS), ("GET", USER)]


def test_scim_reports_both_ids_when_readback_returns_a_different_resource(scim_server, tmp_path):
    server, url = scim_server
    server.wrong_id = True

    assert run_scim(url, tmp_path) == 3

    report = json.loads((tmp_path / "report.json").read_text())
    assert report["operations"][0]["differences"]["id"] == {
        "expected": "recipe-user", "actual": "different-id",
    }
    assert server.calls == [("POST", USERS), ("GET", USER)]


def test_scim_reports_cleanup_details_if_publishing_the_report_fails(
    scim_server, tmp_path, monkeypatch, capsys,
):
    server, url = scim_server
    server.ignore_update = True
    report_path = tmp_path / "report.json"
    report_path.write_text('{"run_id": "previous-run"}', encoding="utf-8")

    def fail_replace(_, target):
        assert target == report_path
        raise PermissionError("test report publication failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    assert run_scim(url, tmp_path) == 3

    error, recovery = capsys.readouterr().err.splitlines()
    assert "report.json was not updated" in error
    recovery = json.loads(recovery)
    assert recovery["run_id"] != "previous-run"
    assert recovery["remaining_resources"] == [
        {"identity_index": 0, "resource_id": "recipe-user", "verified": True},
    ]
    assert json.loads(report_path.read_text()) == {"run_id": "previous-run"}


def test_scim_rejects_a_readback_that_is_not_a_scim_user(scim_server, tmp_path):
    server, url = scim_server
    server.omit_schema = True

    assert run_scim(url, tmp_path) == 3

    report = json.loads((tmp_path / "report.json").read_text())
    assert report["operations"][0]["read_error"] == "invalid_scim_resource"
    assert server.calls == [("POST", USERS), ("GET", USER)]


def test_scim_stops_when_two_creates_return_the_same_resource_id(scim_server, tmp_path):
    server, url = scim_server
    scenario = tmp_path / "two-users.yaml"
    scenario.write_text(SCENARIO.read_text(encoding="utf-8").replace("count: 1", "count: 2"))

    assert run_scim(url, tmp_path, scenario) == 3

    report = json.loads((tmp_path / "report.json").read_text())
    first, second = report["operations"]
    assert first["passed"]
    assert second["write_error"] == "duplicate_resource_id"
    assert [resource["verified"] for resource in report["remaining_resources"]] == [False, False]
    assert server.calls == [("POST", USERS), ("GET", USER), ("POST", USERS), ("GET", USER)]


def test_scim_requires_a_404_readback_before_confirming_deletion(scim_server, tmp_path):
    server, url = scim_server
    server.ignore_delete = True

    assert run_scim(url, tmp_path) == 1

    report = json.loads((tmp_path / "report.json").read_text())
    delete = report["operations"][-1]
    assert delete["write_status"] == 204
    assert delete["read_status"] == 200
    assert delete["differences"] == {
        "state": {"expected": "DELETED", "actual": "DISABLED"},
    }
    assert report["remaining_resources"][0]["verified"] is True


def test_scim_rejects_redirects_without_sending_another_request(scim_server, tmp_path, monkeypatch):
    server, url = scim_server
    server.redirect_create = True
    monkeypatch.setenv("IAM_CHAOS_SCIM_TOKEN", "test-token")

    assert run_scim(url, tmp_path) == 3

    report_text = (tmp_path / "report.json").read_text()
    report = json.loads(report_text)
    assert report["operations"][0]["write_status"] == 303
    assert report["operations"][0]["read_status"] is None
    assert "test-token" not in report_text
    assert server.calls == [("POST", USERS)]


def test_scim_redacts_the_configured_token_from_scenario_metadata(
    scim_server, tmp_path, monkeypatch,
):
    _, url = scim_server
    token = "dummy-bearer-secret"
    monkeypatch.setenv("IAM_CHAOS_SCIM_TOKEN", token)
    scenario = tmp_path / "scenario.yaml"
    scenario.write_text(
        SCENARIO.read_text(encoding="utf-8")
        .replace("name: scim-lifecycle", f"name: scenario-{token}")
        .replace("seed: 42", f"seed: seed-{token}")
        .replace("id: create", f"id: create-{token}"),
        encoding="utf-8",
    )

    assert run_scim(url, tmp_path, scenario) == 0

    raw_report = (tmp_path / "report.json").read_text()
    assert token not in raw_report
    report = json.loads(raw_report)
    assert report["scenario"]["name"] == "scenario-[redacted]"
    assert report["operations"][0]["step_id"] == "create-[redacted]"


@pytest.mark.parametrize(
    ("steps", "message"),
    [
        ("[{action: create}]", "incomplete lifecycle"),
        ("[{action: create, mutations: [event_replay]}]", "mutations are only supported offline"),
    ],
)
def test_scim_rejects_an_unsupported_plan_before_sending_requests(
    scim_server, tmp_path, capsys, steps, message,
):
    server, url = scim_server
    scenario = tmp_path / "scenario.yaml"
    scenario.write_text(
        f"version: 1\nseed: 42\nidentities: {{count: 1}}\nsteps: {steps}\n", encoding="utf-8"
    )

    with pytest.raises(SystemExit) as exc:
        run_scim(url, tmp_path, scenario)

    assert exc.value.code == 2
    assert message in capsys.readouterr().err
    assert server.calls == []
    assert not (tmp_path / "report.json").exists()
