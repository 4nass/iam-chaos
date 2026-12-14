"""Run synthetic identity lifecycles against a SCIM 2.0 test service."""

import ipaddress
import json
import math
import re
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from .engine import ScenarioEngine
from .scim_capabilities import ScimCapabilities, duplicate_outcome
from .spec import ScenarioSpec, ScenarioSpecError


_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
_LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
_LIFECYCLE = ("create", "update", "disable", "delete")
_USER_FIELDS = ("userName", "externalId", "displayName")
_MAX_RESPONSE_BYTES = 1024 * 1024


def _validate_lifecycle(spec: ScenarioSpec) -> None:
    progress: Dict[int, int] = {}
    for step in spec.steps:
        if step.mutations:
            raise ScenarioSpecError(f"step {step.id!r}: mutations are only supported offline")
        for index in step.target_indices(spec.identities.count):
            position = progress.get(index, 0)
            if position == len(_LIFECYCLE) or step.action != _LIFECYCLE[position]:
                raise ScenarioSpecError(
                    f"step {step.id!r}: SCIM identity {index} must follow "
                    "create → update → disable → delete exactly once"
                )
            progress[index] = position + 1
    for index, position in progress.items():
        if position != len(_LIFECYCLE):
            raise ScenarioSpecError(
                f"SCIM identity {index}: incomplete lifecycle, expected {_LIFECYCLE[position]}"
            )


def _users_url(base_url: str) -> str:
    message = "SCIM base URL must use HTTPS or HTTP on a literal loopback address"
    if any(character.isspace() or ord(character) < 32 for character in base_url):
        raise ScenarioSpecError(message)
    try:
        parts = urlsplit(base_url)
        hostname = parts.hostname
        parts.port  # Validate the optional port.
    except ValueError as exc:
        raise ScenarioSpecError(message) from exc
    if not hostname or parts.scheme not in {"http", "https"}:
        raise ScenarioSpecError(message)
    if parts.username is not None or "?" in base_url or "#" in base_url:
        raise ScenarioSpecError("SCIM base URL cannot include credentials, a query, or a fragment")
    if parts.scheme == "http":
        try:
            loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ScenarioSpecError(message)
    return base_url.rstrip("/") + "/Users"


def _usable_identifier(value: Any) -> bool:
    return (
        isinstance(value, str) and bool(value) and value not in {".", ".."}
        and not any(character in value for character in "/\\%")
        and all(character.isprintable() for character in value)
    )


def _location_identifier(users_url: str, location: str) -> Optional[str]:
    if "?" in location or "#" in location or any(
        character.isspace() or not character.isprintable() for character in location
    ):
        return None

    def origin(parts):
        default_port = 443 if parts.scheme == "https" else 80
        return parts.scheme, parts.hostname, parts.port if parts.port is not None else default_port

    try:
        collection = urlsplit(users_url)
        resource = urlsplit(urljoin(users_url, location))
        if resource.username is not None or origin(resource) != origin(collection):
            return None
        prefix = collection.path + "/"
        if not resource.path.startswith(prefix):
            return None
        identifier = unquote(resource.path[len(prefix):], errors="strict")
    except ValueError:
        return None
    return identifier if _usable_identifier(identifier) else None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class _AmbiguousScimAttributes(ValueError):
    """A SCIM JSON object repeats an attribute, ignoring case."""


def _scim_object(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    attributes = {}
    for name, value in pairs:
        key = name.lower()
        if key in attributes:
            raise _AmbiguousScimAttributes
        attributes[key] = value
    return attributes


@dataclass
class _Response:
    status: Optional[int]
    document: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    location: Optional[str] = None


def _created_reference(
    users_url: str, response: _Response, *, check_agreement: bool = False,
) -> Tuple[Optional[str], Optional[str]]:
    if response.error is not None:
        return None, response.error
    raw_id = (response.document or {}).get("id")
    identifier = raw_id if _usable_identifier(raw_id) else None
    if response.location and (raw_id is None or check_agreement):
        location_id = _location_identifier(users_url, response.location)
        if location_id is None:
            return identifier, "invalid_resource_location"
        if raw_id is None:
            return location_id, None
        if identifier is not None and location_id != identifier:
            return identifier, "conflicting_resource_reference"
    if identifier is None and (response.status == 201 or response.document is not None):
        return None, "missing_or_unsupported_resource_id"
    return identifier, None


@dataclass
class _Resource:
    identifier: str
    verified: bool = False


@dataclass
class _Matches:
    status: Optional[int]
    count: Optional[int] = None
    owned_ids: Tuple[str, ...] = ()
    error: Optional[str] = None

    def differences(self, original_id: str) -> Dict[str, Any]:
        if self.count is None:
            return {}
        if self.count != 1:
            return {"matching_users": {"expected": 1, "actual": self.count}}
        if self.owned_ids != (original_id,):
            return {"matches_original_resource": {"expected": True, "actual": False}}
        return {}


def _create_payload(expected: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "schemas": [_USER_SCHEMA],
        **{field: expected[field] for field in _USER_FIELDS},
        "active": True,
    }


class ScimDriver:
    """Run a complete SCIM lifecycle and return a report with write/read results."""

    def __init__(
        self, base_url: str, *, token: Optional[str] = None, timeout: float = 10.0,
    ) -> None:
        self._users_url = _users_url(base_url)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ScenarioSpecError("SCIM timeout must be a positive finite number of seconds")
        if token is not None and not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise ScenarioSpecError("IAM_CHAOS_SCIM_TOKEN must be a valid Bearer token")
        self._token = token
        self._timeout = timeout
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _request(
        self, method: str, url: str, body: Optional[Dict[str, Any]] = None,
        *, get_schema: str = _USER_SCHEMA, post_statuses: Tuple[int, ...] = (201,),
    ) -> _Response:
        headers = {"Accept": "application/scim+json", "Cache-Control": "no-cache"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/scim+json"
        request = Request(url, method=method, headers=headers, data=data)
        status = None
        try:
            try:
                response = self._opener.open(request, timeout=self._timeout)
            except HTTPError as exc:
                response = exc
            with response:
                status = response.getcode()
                reads_document = (method == "GET" and status == 200) or (
                    method == "POST" and status in post_statuses
                )
                if not reads_document:
                    return _Response(status)
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    return _Response(status, error="response_too_large")
                location = response.headers.get("Location") if method == "POST" and status < 300 else None
                if method == "POST" and not raw:
                    return _Response(status, location=location)
                try:
                    document = json.loads(raw, object_pairs_hook=_scim_object)
                except _AmbiguousScimAttributes:
                    return _Response(status, error="ambiguous_scim_attributes")
                except (ValueError, RecursionError):
                    return _Response(status, error="invalid_json_response")
                if not isinstance(document, dict):
                    return _Response(status, error="invalid_scim_resource")
                if method == "GET":
                    schemas = document.get("schemas")
                    if not isinstance(schemas, list) or get_schema not in schemas:
                        return _Response(status, error="invalid_scim_resource")
                return _Response(status, document, location=location)
        except (OSError, HTTPException, ValueError, OverflowError):
            return _Response(status, error="transport_error")

    def _public_text(self, value: Any) -> Optional[str]:
        if not isinstance(value, str):
            return None
        if self._token and self._token in value:
            return value.replace(self._token, "[redacted]")
        return value

    @staticmethod
    def _project(document: Dict[str, Any]) -> Dict[str, Any]:
        active = document.get("active")
        state = "UNKNOWN"
        if isinstance(active, bool):
            state = "ACTIVE" if active else "DISABLED"
        projection: Dict[str, Any] = {"state": state}
        for name in _USER_FIELDS:
            value = document.get(name.lower())
            projection[name] = value if isinstance(value, str) else None
        return projection

    def _read_resource(self, resource: _Resource, external_id: str) -> _Response:
        resource.verified = False
        read = self._request("GET", self._resource_url(resource))
        if read.document is not None:
            resource.verified = (
                read.document.get("id") == resource.identifier
                and read.document.get("externalid") == external_id
            )
            if not resource.verified:
                read.error = "resource_ownership_not_verified"
        elif read.status != 404 and read.error is None:
            read.error = "unexpected_read_status"
        return read

    def _compare_state(
        self, expected: Dict[str, Any], read: Optional[_Response],
        resource: Optional[_Resource], *, absent_state: str = "ABSENT",
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        if read is None or (read.document is None and read.status != 404):
            return None, {}
        actual = self._project(read.document) if read.document is not None else {"state": absent_state}
        public = {
            field: value if field == "state" else self._public_text(value)
            for field, value in actual.items()
        }
        differences = {
            field: {"expected": value, "actual": public.get(field)}
            for field, value in expected.items() if value != actual.get(field)
        }
        if resource is not None and read.document is not None:
            identifier = read.document.get("id")
            if identifier != resource.identifier:
                differences["id"] = {
                    "expected": self._public_text(resource.identifier),
                    "actual": self._public_text(identifier),
                }
        return public, differences

    def _operate(
        self,
        event: Dict[str, Any],
        run_id: str,
        resources: Dict[int, _Resource],
        issued_ids: Dict[str, int],
    ) -> Dict[str, Any]:
        index = event["identity_index"]
        action = event["action"]
        external_id = f"iamchaos-{run_id}-{index}"
        name = event["payload"]["name"]["formatted"]
        expected = {"state": event["expected"]["state_after"]}
        if action != "delete":
            expected.update({
                "userName": f"{external_id}@example.test",
                "externalId": external_id,
                "displayName": name if action == "create" else f"{name} (updated)",
            })

        resource = resources.get(index)
        if action == "create":
            write = self._request("POST", self._users_url, _create_payload(expected))
            valid_statuses = {201}
            identifier, write.error = _created_reference(self._users_url, write)
            if identifier is not None:
                resource = _Resource(identifier)
                resources[index] = resource
                previous_index = issued_ids.get(identifier)
                if previous_index is None:
                    issued_ids[identifier] = index
                else:
                    write.error = "duplicate_resource_id"
                    previous_resource = resources.get(previous_index)
                    if previous_resource is not None:
                        previous_resource.verified = False
        else:
            # A previous successful read verified the provider ID and this run's externalId.
            assert resource is not None and resource.verified
            url = self._resource_url(resource)
            if action == "delete":
                write = self._request("DELETE", url)
                valid_statuses = {204}
            else:
                field, value = ("active", False) if action == "disable" else (
                    "displayName", expected["displayName"]
                )
                write = self._request("PATCH", url, {
                    "schemas": [_PATCH_SCHEMA],
                    "Operations": [{"op": "replace", "path": field, "value": value}],
                })
                valid_statuses = {200, 204}

        read = None
        if resource is not None:
            read = self._read_resource(resource, external_id)
            if write.error == "duplicate_resource_id":
                resource.verified = False
            if action == "delete" and read.status == 404 and write.status == 204 and write.error is None:
                resources.pop(index)

        write_error = write.error
        if write.status not in valid_statuses and write_error is None:
            write_error = "unexpected_write_status"
        read_error = read.error if read is not None else None
        error = write_error or read_error
        actual, comparisons = self._compare_state(
            expected, read, resource, absent_state="DELETED" if action == "delete" else "ABSENT"
        )
        return {
            "event_id": event["event_id"],
            "identity_id": event["identity_id"],
            "identity_index": index,
            "step_id": self._public_text(event["payload"]["metadata"]["scenario_step"]),
            "time_seconds": event["time_seconds"],
            "action": action,
            "expected": expected,
            "actual": actual,
            "write_status": write.status,
            "read_status": read.status if read else None,
            "resource_id": self._public_text(resource.identifier) if resource else None,
            "differences": comparisons,
            "write_error": write_error,
            "read_error": read_error,
            "error": error,
            "passed": error is None and not comparisons,
        }

    def _resource_url(self, resource: _Resource) -> str:
        return f"{self._users_url}/{quote(resource.identifier, safe='')}"

    def _find_matching_users(self, expected: Dict[str, Any]) -> _Matches:
        filter_value = json.dumps(expected["userName"])
        query = urlencode({
            "filter": f"userName eq {filter_value}",
            "attributes": "id,userName,externalId",
            "startIndex": 1,
            "count": 2,
        })
        response = self._request("GET", f"{self._users_url}?{query}", get_schema=_LIST_SCHEMA)
        if response.document is None:
            return _Matches(response.status, error=response.error or "unexpected_lookup_status")
        count = response.document.get("totalresults")
        rows = response.document.get("resources", [])
        if (type(count) is not int or count < 0 or not isinstance(rows, list)
                or len(rows) > min(count, 2) or (count > 0 and not rows)):
            return _Matches(response.status, error="invalid_user_list")
        start = response.document.get("startindex", 1)
        size = response.document.get("itemsperpage", len(rows))
        if type(start) is not int or start != 1 or type(size) is not int or size != len(rows):
            return _Matches(response.status, error="invalid_user_list")
        owned_ids = []
        seen_ids = set()
        username = expected["userName"].casefold()
        for row in rows:
            if not isinstance(row, dict):
                return _Matches(response.status, error="invalid_user_list")
            identifier = row.get("id")
            if not _usable_identifier(identifier) or identifier in seen_ids:
                return _Matches(response.status, error="invalid_user_list")
            value = row.get("username")
            if not isinstance(value, str) or value.casefold() != username:
                return _Matches(response.status, error="user_filter_not_applied")
            seen_ids.add(identifier)
            if row.get("externalid") == expected["externalId"]:
                owned_ids.append(identifier)
        return _Matches(response.status, count, tuple(owned_ids))

    def _check_duplicate(
        self, create: Dict[str, Any], resource: _Resource, capabilities: ScimCapabilities,
        additional_resources: Dict[str, int],
    ) -> Dict[str, Any]:
        expected = create["expected"]
        allowed = capabilities.accepted_duplicates()
        index = create["identity_index"]
        before = self._find_matching_users(expected)
        for identifier in before.owned_ids:
            if identifier != resource.identifier:
                additional_resources[identifier] = index
        result = {
            **{field: create[field] for field in ("identity_id", "identity_index", "step_id", "time_seconds", "resource_id")},
            "event_id": f"{create['event_id']}:duplicate",
            "action": "duplicate_create",
            "expected": expected,
            "actual": None,
            "accepted_outcomes": allowed,
            "actual_outcome": None,
            "write_attempted": False,
            "write_status": None,
            "read_status": None,
            "write_error": None,
            "read_error": None,
            "precheck_status": before.status,
            "precheck_matching_users": before.count,
            "lookup_status": None,
            "lookup_error": before.error,
            "matching_users": None,
            "differences": before.differences(resource.identifier),
            "error": before.error,
            "passed": False,
        }
        if before.error or result["differences"]:
            return result

        write = self._request(
            "POST", self._users_url, _create_payload(expected), post_statuses=(200, 201, 409)
        )
        read = self._read_resource(resource, expected["externalId"])
        matches = self._find_matching_users(expected)
        for identifier in matches.owned_ids:
            if identifier != resource.identifier:
                additional_resources[identifier] = index
        actual, differences = self._compare_state(expected, read, resource)
        differences.update(matches.differences(resource.identifier))

        response = {}
        response_id = None
        write_error = write.error
        if write.status in (200, 201):
            response = write.document or {}
            response_id, write_error = _created_reference(
                self._users_url, write, check_agreement=True
            )
        if response_id is not None and response_id != resource.identifier:
            differences["response_id"] = {
                "expected": self._public_text(resource.identifier),
                "actual": self._public_text(response_id),
            }
            if write.status == 201 or response.get("externalid") == expected["externalId"]:
                additional_resources[response_id] = index
        if response:
            if "schemas" in response:
                schemas = response["schemas"]
                if not isinstance(schemas, list) or _USER_SCHEMA not in schemas:
                    write_error = write_error or "invalid_scim_resource"
            for field, value in self._project(response).items():
                attribute = "active" if field == "state" else field.lower()
                if attribute in response and value != expected[field]:
                    differences[f"response.{field}"] = {
                        "expected": expected[field],
                        "actual": value if field == "state" else self._public_text(value),
                    }

        error = write_error or read.error or matches.error
        outcome = duplicate_outcome(write.status)
        if write.status == 201:
            outcome = "created"
        if write.status == 409 and write.document is not None and "scimtype" in write.document:
            scim_type = write.document["scimtype"]
            if scim_type != "uniqueness":
                differences["scimType"] = {
                    "expected": "uniqueness", "actual": self._public_text(scim_type),
                }
                outcome = "not_verified"
        if outcome is None and write_error is None:
            write_error = "unexpected_write_status"
            error = write_error
        if outcome == "idempotent" and (error or differences):
            outcome = "not_verified"
        outcome_allowed = outcome in allowed and write.status in allowed[outcome]
        if not outcome_allowed:
            differences["outcome"] = {
                "expected": allowed,
                "actual": {"outcome": outcome, "status": write.status},
            }
        result.update(
            actual=actual,
            actual_outcome=outcome,
            write_attempted=True,
            write_status=write.status,
            read_status=read.status,
            write_error=write_error,
            read_error=read.error,
            lookup_status=matches.status,
            lookup_error=matches.error,
            matching_users=matches.count,
            differences=differences,
            error=error,
            passed=error is None and not differences,
        )
        return result

    def run(
        self, spec: ScenarioSpec, *, capabilities: Optional[ScimCapabilities] = None,
    ) -> Dict[str, Any]:
        """Validate the plan, run in logical order, and stop at the first failed check."""
        _validate_lifecycle(spec)
        plan = ScenarioEngine().run(spec)
        run_id = uuid4().hex
        resources: Dict[int, _Resource] = {}
        issued_ids: Dict[str, int] = {}
        additional_resources: Dict[str, int] = {}
        operations = []
        for event in plan.events:
            result = self._operate(event, run_id, resources, issued_ids)
            operations.append(result)
            if not result["passed"]:
                break
            if capabilities is not None and result["action"] == "create":
                index = result["identity_index"]
                duplicate = self._check_duplicate(
                    result, resources[index], capabilities, additional_resources
                )
                operations.append(duplicate)
                if not duplicate["passed"]:
                    break

        passed = sum(result["passed"] for result in operations)
        scenario = dict(plan.scenario)
        for field in ("name", "seed"):
            if isinstance(scenario[field], str):
                scenario[field] = self._public_text(scenario[field])
        remaining_resources = [
            {"identity_index": index, "resource_id": self._public_text(resource.identifier),
             "verified": resource.verified and resource.identifier not in additional_resources}
            for index, resource in resources.items()
        ]
        remaining_resources.extend(
            {"identity_index": index, "resource_id": self._public_text(identifier),
             "verified": False}
            for identifier, index in additional_resources.items()
            if identifier not in issued_ids
        )
        report = {
            "schema_version": "iam-chaos.scim-report/v1",
            "scenario": scenario,
            "seed_hash": plan.seed_hash,
            "run_id": run_id,
            "operations": operations,
            "summary": {"passed": passed, "failed": len(operations) - passed},
            "remaining_resources": remaining_resources,
        }
        if capabilities is not None:
            report["capabilities"] = capabilities.report_reference()
        return report
