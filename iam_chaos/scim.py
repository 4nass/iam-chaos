"""Run synthetic identity lifecycles against a SCIM 2.0 test service."""

import ipaddress
import json
import math
import re
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any, Dict, Optional
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from .engine import ScenarioEngine
from .spec import ScenarioSpec, ScenarioSpecError


_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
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


@dataclass
class _Response:
    status: Optional[int]
    document: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    location: Optional[str] = None


@dataclass
class _Resource:
    identifier: str
    verified: bool = False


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
            with self._opener.open(request, timeout=self._timeout) as response:
                status = response.status
                if (method, status) not in {("POST", 201), ("GET", 200)}:
                    return _Response(status)
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    return _Response(status, error="response_too_large")
                location = response.headers.get("Location") if method == "POST" else None
                if method == "POST" and not raw:
                    return _Response(status, location=location)
                try:
                    document = json.loads(raw)
                except (ValueError, RecursionError):
                    return _Response(status, error="invalid_json_response")
                if not isinstance(document, dict):
                    return _Response(status, error="invalid_scim_resource")
                normalized = {name.lower(): value for name, value in document.items()}
                if len(normalized) != len(document):
                    return _Response(status, error="ambiguous_scim_attributes")
                if method == "GET":
                    schemas = normalized.get("schemas")
                    if not isinstance(schemas, list) or _USER_SCHEMA not in schemas:
                        return _Response(status, error="invalid_scim_resource")
                return _Response(status, normalized, location=location)
        except HTTPError as exc:
            exc.close()
            return _Response(exc.code)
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
            write = self._request("POST", self._users_url, {
                "schemas": [_USER_SCHEMA],
                **{field: expected[field] for field in _USER_FIELDS},
                "active": True,
            })
            valid_statuses = {201}
            identifier = (write.document or {}).get("id")
            if identifier is None and write.location:
                identifier = _location_identifier(self._users_url, write.location)
                if identifier is None:
                    write.error = "invalid_resource_location"
            if _usable_identifier(identifier):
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
            elif write.status == 201 and write.error is None:
                write.error = "missing_or_unsupported_resource_id"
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
        actual = None
        read_error = None
        read_identifier = None
        if resource is not None:
            resource.verified = False
            read = self._request("GET", self._resource_url(resource))
            read_error = read.error
            if read.status == 404:
                actual = {"state": "DELETED" if action == "delete" else "ABSENT"}
                if action == "delete" and write.status == 204 and write.error is None:
                    resources.pop(index)
            elif read.document is not None:
                actual = self._project(read.document)
                read_identifier = read.document.get("id")
                ownership_matches = (
                    read_identifier == resource.identifier
                    and read.document.get("externalid") == external_id
                )
                resource.verified = ownership_matches and write.error != "duplicate_resource_id"
                if not ownership_matches:
                    read_error = "resource_ownership_not_verified"
            elif read_error is None:
                read_error = "unexpected_read_status"

        write_error = write.error
        if write.status not in valid_statuses and write_error is None:
            write_error = "unexpected_write_status"
        error = write_error or read_error
        comparisons = {}
        public_actual = actual
        if actual is not None:
            public_actual = {
                field: value if field == "state" else self._public_text(value)
                for field, value in actual.items()
            }
            comparisons = {
                field: {"expected": value, "actual": public_actual.get(field)}
                for field, value in expected.items() if value != actual.get(field)
            }
        if resource is not None and read is not None and read.document is not None:
            if read_identifier != resource.identifier:
                comparisons["id"] = {
                    "expected": self._public_text(resource.identifier),
                    "actual": self._public_text(read_identifier),
                }
        return {
            "event_id": event["event_id"],
            "identity_id": event["identity_id"],
            "identity_index": index,
            "step_id": self._public_text(event["payload"]["metadata"]["scenario_step"]),
            "time_seconds": event["time_seconds"],
            "action": action,
            "expected": expected,
            "actual": public_actual,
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

    def run(self, spec: ScenarioSpec) -> Dict[str, Any]:
        """Validate the plan, run in logical order, and stop at the first failed check."""
        _validate_lifecycle(spec)
        plan = ScenarioEngine().run(spec)
        run_id = uuid4().hex
        resources: Dict[int, _Resource] = {}
        issued_ids: Dict[str, int] = {}
        operations = []
        for event in plan.events:
            result = self._operate(event, run_id, resources, issued_ids)
            operations.append(result)
            if not result["passed"]:
                break

        passed = sum(result["passed"] for result in operations)
        scenario = dict(plan.scenario)
        for field in ("name", "seed"):
            if isinstance(scenario[field], str):
                scenario[field] = self._public_text(scenario[field])
        return {
            "schema_version": "iam-chaos.scim-report/v1",
            "scenario": scenario,
            "seed_hash": plan.seed_hash,
            "run_id": run_id,
            "operations": operations,
            "summary": {"passed": passed, "failed": len(operations) - passed},
            "remaining_resources": [
                {"identity_index": index, "resource_id": self._public_text(resource.identifier),
                 "verified": resource.verified}
                for index, resource in resources.items()
            ],
        }
