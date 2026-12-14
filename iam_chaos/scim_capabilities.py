"""Versioned expectations for a SCIM test target."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .spec import ScenarioSpecError, _load_yaml_file, _mapping, _string


_STATUS_OUTCOMES = {409: "conflict", 412: "conflict", 200: "idempotent"}


def duplicate_outcome(status: Optional[int]) -> Optional[str]:
    """Classify the HTTP response before checking the persisted state."""
    return _STATUS_OUTCOMES.get(status) if status is not None else None


@dataclass(frozen=True)
class ScimCapabilities:
    name: str
    version: int
    conflict: Tuple[int, ...]
    idempotent: Tuple[int, ...]

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version != 1:
            raise ScenarioSpecError("version: expected integer 1")
        _string(self.name, "name")
        for outcome, statuses in (("conflict", self.conflict), ("idempotent", self.idempotent)):
            path = f"duplicate_create.{outcome}"
            if not isinstance(statuses, tuple):
                raise ScenarioSpecError(f"{path}: expected a tuple of HTTP statuses")
            allowed = [status for status, meaning in _STATUS_OUTCOMES.items() if meaning == outcome]
            for index, status in enumerate(statuses):
                if type(status) is not int or status not in allowed:
                    codes = ", ".join(str(code) for code in allowed)
                    raise ScenarioSpecError(f"{path}[{index}]: expected one of {codes}")
                if status in statuses[:index]:
                    raise ScenarioSpecError(f"{path}[{index}]: duplicate HTTP status {status}")
        if not (self.conflict or self.idempotent):
            raise ScenarioSpecError("duplicate_create: declare at least one accepted outcome")

    def accepted_duplicates(self) -> Dict[str, List[int]]:
        return {
            outcome: list(statuses)
            for outcome, statuses in (("conflict", self.conflict), ("idempotent", self.idempotent))
            if statuses
        }

    def report_reference(self) -> Dict[str, Any]:
        """Identify the profile without publishing its user-supplied label."""
        definition = {
            "version": self.version,
            "name": self.name,
            "duplicate_create": {
                outcome: sorted(statuses)
                for outcome, statuses in self.accepted_duplicates().items()
            },
        }
        encoded = json.dumps(definition, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return {"version": self.version, "profile_hash": hashlib.sha256(encoded).hexdigest()}

    @classmethod
    def from_dict(cls, value: Any) -> "ScimCapabilities":
        raw = _mapping(value, "capabilities", {"version", "name", "duplicate_create"})
        rules = _mapping(raw.get("duplicate_create"), "duplicate_create", {"conflict", "idempotent"})
        statuses: Dict[str, Tuple[int, ...]] = {}
        for outcome, values in rules.items():
            path = f"duplicate_create.{outcome}"
            if not isinstance(values, list) or not values:
                raise ScenarioSpecError(f"{path}: expected a non-empty list of HTTP statuses")
            statuses[outcome] = tuple(values)
        return cls(
            raw.get("name"), raw.get("version"),
            statuses.get("conflict", ()), statuses.get("idempotent", ()),
        )


def load_scim_capabilities(path: Path) -> ScimCapabilities:
    """Read and validate a YAML capabilities profile before contacting a target."""
    return _load_yaml_file(path, "SCIM capabilities", ScimCapabilities.from_dict)
