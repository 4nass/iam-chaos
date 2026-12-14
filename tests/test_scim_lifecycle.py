"""Exercise the CLI against a local HTTP server implementing the SCIM lifecycle."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from iam_chaos.scim_capabilities import ScimCapabilities
from iam_chaos.spec import ScenarioSpecError
from scenario_cli import main


SCENARIO = Path(__file__).resolve().parents[1] / "examples/scenarios/scim-lifecycle.yaml"
USERS = "/scim/v2/Users"
USER = USERS + "/recipe-user"
USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"


@pytest.fixture
def scim_server(monkeypatch):
    monkeypatch.delenv("IAM_CHAOS_SCIM_TOKEN", raising=False)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, document=None, *, location=None, repeated_total=False):
            self.send_response(status)
            if location is not None:
                self.send_header("Location", location)
            if document is not None:
                if self.server.uppercase_attributes:
                    document = {key.upper(): value for key, value in document.items()}
                body = json.dumps(document).encode()
                if repeated_total:
                    body = b'{"totalResults": 2, ' + body[1:]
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
            if self.server.duplicate_status is not None and self.server.user is not None:
                # The probe must submit the same payload as the first create.
                original = {key: value for key, value in self.server.user.items() if key != "id"}
                if user != original:
                    self.reply(400)
                    return
                status = self.server.duplicate_status
                self.server.duplicate_attempted = True
                if self.server.duplicate_creates_extra:
                    self.server.extra_user = {**user, "id": "second-recipe-user"}
                if self.server.duplicate_disables_user:
                    self.server.user["active"] = False
                response = None
                if status == 200:
                    response = {**self.server.user, **self.server.duplicate_response_override}
                if status == 409 and self.server.duplicate_conflict_type:
                    response = {
                        "schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
                        "status": "409",
                        "scimType": self.server.duplicate_conflict_type,
                    }
                self.reply(status, response, location=self.server.duplicate_location)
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
            parsed = urlsplit(self.path)
            if parsed.path == USERS and parsed.query:
                self.list_matches(parse_qs(parsed.query))
                return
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

        def list_matches(self, query):
            if self.server.filter_status != 200:
                self.reply(self.server.filter_status)
                return
            if self.server.duplicate_attempted and self.server.after_duplicate_filter_status != 200:
                self.reply(self.server.after_duplicate_filter_status)
                return
            user = self.server.user
            if user is None or query.get("filter") != [f'userName eq "{user["userName"]}"']:
                self.reply(400)
                return
            matching_users = [user]
            if self.server.extra_user:
                matching_users.append(self.server.extra_user)
            if self.server.filter_changes_case:
                matching_users = [
                    {**match, "userName": match["userName"].upper()}
                    for match in matching_users
                ]
            document = {
                "schemas": [LIST_SCHEMA],
                "totalResults": len(matching_users),
                "Resources": matching_users,
            }
            if self.server.duplicate_attempted:
                document.update(self.server.lookup_override)
            self.reply(
                200, document,
                repeated_total=self.server.duplicate_attempted and self.server.repeated_total,
            )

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
        server.duplicate_status = None
        server.duplicate_attempted = False
        server.duplicate_location = None
        server.duplicate_response_override = {}
        server.duplicate_conflict_type = None
        server.filter_changes_case = False
        server.lookup_override = {}
        server.repeated_total = False
        server.duplicate_creates_extra = False
        server.duplicate_disables_user = False
        server.extra_user = None
        server.filter_status = 200
        server.after_duplicate_filter_status = 200
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server, f"http://127.0.0.1:{server.server_port}/scim/v2"
        finally:
            server.shutdown()
            thread.join()


def run_scim(url, output, scenario=SCENARIO, *, capabilities=None):
    args = ["run-scim", str(scenario), "--base-url", url, "--output-dir", str(output)]
    if capabilities is not None:
        args.extend(["--capabilities", str(capabilities)])
    return main(args)


def capability_profile(tmp_path, rules, *, name="recipe"):
    path = tmp_path / "capabilities.yaml"
    path.write_text(f"version: 1\nname: {name}\nduplicate_create: {rules}\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(("version", "name", "conflict", "idempotent", "message"), [
    (2, "recipe", (409,), (), "version: expected integer 1"),
    (1, "recipe", (403,), (), "duplicate_create.conflict[0]"),
    (1, "recipe", (), (), "declare at least one accepted outcome"),
    (1, "", (409,), (), "name: expected a non-empty string"),
])
def test_scim_python_profiles_conform_to_the_same_rules(
    version, name, conflict, idempotent, message,
):
    with pytest.raises(ScenarioSpecError) as exc:
        ScimCapabilities(name, version, conflict, idempotent)
    assert message in str(exc.value)


@pytest.mark.parametrize(("status", "rules", "outcome", "accepted"), [
    (409, "{conflict: [409]}", "conflict", {"conflict": [409]}),
    (412, "{conflict: [409, 412]}", "conflict", {"conflict": [409, 412]}),
    (200, "{idempotent: [200]}", "idempotent", {"idempotent": [200]}),
    (200, "{conflict: [409], idempotent: [200]}", "idempotent",
     {"conflict": [409], "idempotent": [200]}),
])
def test_scim_accepts_a_declared_duplicate_outcome(scim_server, tmp_path, status, rules, outcome, accepted):
    server, url = scim_server
    server.duplicate_status = status
    profile = capability_profile(tmp_path, rules)

    assert run_scim(url, tmp_path, capabilities=profile) == 0

    report = json.loads((tmp_path / "report.json").read_text())
    create, duplicate, update, disable, delete = report["operations"]
    assert [row["action"] for row in (create, duplicate, update, disable, delete)] == [
        "create", "duplicate_create", "update", "disable", "delete",
    ]
    assert duplicate["actual_outcome"] == outcome
    assert duplicate["accepted_outcomes"] == accepted
    assert duplicate["write_status"] == status
    assert duplicate["actual"] == create["actual"]
    assert duplicate["matching_users"] == 1
    assert report["remaining_resources"] == []
    profile_reference = report["capabilities"]
    assert profile_reference["version"] == 1
    assert len(profile_reference["profile_hash"]) == 64


def test_scim_report_uses_an_opaque_reference_for_profile_labels(scim_server, tmp_path):
    server, url = scim_server
    server.duplicate_status = 409
    private_label = "https://scim.internal.test/tenant"
    profile = capability_profile(tmp_path, "{conflict: [409]}", name=private_label)

    assert run_scim(url, tmp_path, capabilities=profile) == 0

    report_text = (tmp_path / "report.json").read_text()
    assert private_label not in report_text
    assert "profile_hash" in json.loads(report_text)["capabilities"]


@pytest.mark.parametrize(("status", "rules"), [
    (200, "{conflict: [409]}"),
    (409, "{idempotent: [200]}"),
    (412, "{conflict: [409]}"),
])
def test_scim_disallows_responses_outside_the_profile(scim_server, tmp_path, status, rules):
    server, url = scim_server
    server.duplicate_status = status
    profile = capability_profile(tmp_path, rules)

    assert run_scim(url, tmp_path, capabilities=profile) == 1

    report = json.loads((tmp_path / "report.json").read_text())
    _, duplicate = report["operations"]
    assert duplicate["differences"]["outcome"]["actual"]["status"] == status
    assert duplicate["matching_users"] == 1
    assert duplicate["error"] is None


def test_scim_rejects_an_idempotent_status_when_an_extra_account_exists(scim_server, tmp_path):
    server, url = scim_server
    server.duplicate_status = 200
    server.duplicate_creates_extra = True
    profile = capability_profile(tmp_path, "{idempotent: [200]}")

    assert run_scim(url, tmp_path, capabilities=profile) == 1

    report = json.loads((tmp_path / "report.json").read_text())
    _, duplicate = report["operations"]
    assert duplicate["matching_users"] == 2
    assert duplicate["differences"]["matching_users"] == {"expected": 1, "actual": 2}
    assert duplicate["actual_outcome"] == "not_verified"
    assert report["remaining_resources"] == [
        {"identity_index": 0, "resource_id": "recipe-user", "verified": True},
        {"identity_index": 0, "resource_id": "second-recipe-user", "verified": False},
    ]


def test_scim_rejects_an_allowed_status_when_the_original_user_changes(scim_server, tmp_path):
    server, url = scim_server
    server.duplicate_status = 409
    server.duplicate_disables_user = True
    profile = capability_profile(tmp_path, "{conflict: [409]}")

    assert run_scim(url, tmp_path, capabilities=profile) == 1

    report = json.loads((tmp_path / "report.json").read_text())
    _, duplicate = report["operations"]
    assert duplicate["actual_outcome"] == "conflict"
    assert duplicate["matching_users"] == 1
    assert duplicate["differences"] == {
        "state": {"expected": "ACTIVE", "actual": "DISABLED"},
    }


def test_scim_rejects_an_idempotent_response_with_conflicting_resource_links(scim_server, tmp_path):
    server, url = scim_server
    server.duplicate_status = 200
    server.duplicate_location = USERS + "/another-user"
    profile = capability_profile(tmp_path, "{idempotent: [200]}")

    assert run_scim(url, tmp_path, capabilities=profile) == 3

    report = json.loads((tmp_path / "report.json").read_text())
    _, duplicate = report["operations"]
    assert duplicate["write_error"] == "conflicting_resource_reference"
    assert duplicate["matching_users"] == 1
    assert duplicate["actual_outcome"] == "not_verified"


def test_scim_rejects_an_idempotent_reply_with_contradictory_attributes(scim_server, tmp_path):
    server, url = scim_server
    server.duplicate_status = 200
    server.duplicate_response_override = {"active": False}
    profile = capability_profile(tmp_path, "{idempotent: [200]}")

    assert run_scim(url, tmp_path, capabilities=profile) == 1

    duplicate = json.loads((tmp_path / "report.json").read_text())["operations"][-1]
    assert duplicate["actual"]["state"] == "ACTIVE"
    assert duplicate["differences"]["response.state"] == {
        "expected": "ACTIVE", "actual": "DISABLED",
    }


@pytest.mark.parametrize(("scim_type", "exit_code"), [
    ("uniqueness", 0), ("mutability", 1),
])
def test_scim_checks_the_declared_meaning_of_a_409_error(
    scim_server, tmp_path, scim_type, exit_code,
):
    server, url = scim_server
    server.duplicate_status = 409
    server.duplicate_conflict_type = scim_type
    profile = capability_profile(tmp_path, "{conflict: [409]}")

    assert run_scim(url, tmp_path, capabilities=profile) == exit_code

    duplicate = json.loads((tmp_path / "report.json").read_text())["operations"][1]
    if exit_code:
        assert duplicate["differences"]["scimType"] == {
            "expected": "uniqueness", "actual": "mutability",
        }
    else:
        assert duplicate["actual_outcome"] == "conflict"


def test_scim_matches_user_names_case_insensitively_in_filtered_lists(scim_server, tmp_path):
    server, url = scim_server
    server.duplicate_status = 409
    server.filter_changes_case = True
    profile = capability_profile(tmp_path, "{conflict: [409]}")

    assert run_scim(url, tmp_path, capabilities=profile) == 0

    duplicate = json.loads((tmp_path / "report.json").read_text())["operations"][1]
    assert duplicate["matching_users"] == 1
    assert duplicate["actual"] == duplicate["expected"]


@pytest.mark.parametrize("lookup_override", [{"startIndex": 2}, {"itemsPerPage": 0}])
def test_scim_rejects_inconsistent_pagination_as_uniqueness_evidence(
    scim_server, tmp_path, lookup_override,
):
    server, url = scim_server
    server.duplicate_status = 200
    server.lookup_override = lookup_override
    profile = capability_profile(tmp_path, "{idempotent: [200]}")

    assert run_scim(url, tmp_path, capabilities=profile) == 3

    report = json.loads((tmp_path / "report.json").read_text())
    assert report["operations"][-1]["lookup_error"] == "invalid_user_list"


def test_scim_rejects_a_lookup_that_repeats_the_result_count(scim_server, tmp_path):
    server, url = scim_server
    server.duplicate_status = 200
    server.repeated_total = True
    profile = capability_profile(tmp_path, "{idempotent: [200]}")

    assert run_scim(url, tmp_path, capabilities=profile) == 3

    report = json.loads((tmp_path / "report.json").read_text())
    assert report["operations"][-1]["lookup_error"] == "ambiguous_scim_attributes"


def test_scim_does_not_probe_duplicates_when_the_target_cannot_filter(scim_server, tmp_path):
    server, url = scim_server
    server.filter_status = 400
    profile = capability_profile(tmp_path, "{conflict: [409]}")

    assert run_scim(url, tmp_path, capabilities=profile) == 3

    report = json.loads((tmp_path / "report.json").read_text())
    assert report["operations"][-1]["precheck_status"] == 400
    assert report["operations"][-1]["write_status"] is None
    assert [method for method, _ in server.calls] == ["POST", "GET", "GET"]


def test_scim_recovery_does_not_claim_a_duplicate_post_when_precheck_stops_the_run(
    scim_server, tmp_path, monkeypatch, capsys,
):
    server, url = scim_server
    server.filter_status = 400
    profile = capability_profile(tmp_path, "{conflict: [409]}")

    def fail_replace(_, target):
        assert target == tmp_path / "report.json"
        raise PermissionError("test report publication failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    assert run_scim(url, tmp_path, capabilities=profile) == 3

    recovery = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert "unconfirmed_create_external_id" not in recovery
    assert recovery["remaining_resources"][0]["resource_id"] == "recipe-user"


@pytest.mark.parametrize("publication_fails", [False, True])
def test_scim_preserves_a_created_candidate_without_a_successful_lookup(
    scim_server, tmp_path, monkeypatch, capsys, publication_fails,
):
    server, url = scim_server
    server.duplicate_status = 201
    server.duplicate_location = USERS + "/other-recipe-user"
    server.after_duplicate_filter_status = 503
    profile = capability_profile(tmp_path, "{idempotent: [200]}")

    def fail_replace(_, target):
        assert target == tmp_path / "report.json"
        raise PermissionError("test report publication failure")

    if publication_fails:
        monkeypatch.setattr(Path, "replace", fail_replace)
    assert run_scim(url, tmp_path, capabilities=profile) == 3

    if publication_fails:
        report = json.loads(capsys.readouterr().err.splitlines()[-1])
    else:
        report = json.loads((tmp_path / "report.json").read_text())
    assert report["remaining_resources"] == [
        {"identity_index": 0, "resource_id": "recipe-user", "verified": True},
        {"identity_index": 0, "resource_id": "other-recipe-user", "verified": False},
    ]


@pytest.mark.parametrize(("rules", "message"), [
    ("{conflict: [200]}", "duplicate_create.conflict[0]"),
    ("{idempotent: [true]}", "duplicate_create.idempotent[0]"),
    ("{conflict: [409, 409]}", "duplicate HTTP status 409"),
    ("{conflict: [409], conflict: [412]}", "duplicate key 'conflict'"),
    ("{typo: [409]}", "duplicate_create.typo"),
    ("{}", "declare at least one accepted outcome"),
])
def test_scim_rejects_an_invalid_profile_before_contacting_the_target(
    scim_server, tmp_path, capsys, rules, message,
):
    server, url = scim_server
    profile = capability_profile(tmp_path, rules)

    with pytest.raises(SystemExit) as exc:
        run_scim(url, tmp_path, capabilities=profile)

    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert str(profile) in error
    assert message in error
    assert server.calls == []
    assert not (tmp_path / "report.json").exists()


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
