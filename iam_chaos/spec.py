"""Versioned YAML scenario specification."""

import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, Optional, TypeVar, Union

from .clock import parse_duration
from .generator import INITIAL_EMAIL_DOMAINS
from .model import CanonicalIdentity, CredentialProfile, NameAttribute
from .mutators import DELIVERY_MUTATIONS, PAYLOAD_MUTATORS, email_count_after_update


SUPPORTED_VERSION = 1
_T = TypeVar("_T")
_REMOVABLE_FIELDS = (
    {item.name for item in fields(CanonicalIdentity)} - {"metadata"}
) | {f"name.{item.name}" for item in fields(NameAttribute)}


class ScenarioSpecError(ValueError):
    """Raised when a scenario is invalid or unsupported."""


@dataclass(frozen=True)
class MutationSpec:
    type: str
    params: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_raw(
        cls,
        raw: Any,
        *,
        path: str = "mutation",
        identity_count: Optional[int] = None,
        email_count: Optional[int] = None,
    ) -> "MutationSpec":
        if isinstance(raw, str):
            raw = {"type": raw}
        if not isinstance(raw, Mapping):
            raise ScenarioSpecError(f"{path}: expected a mutation name or a mapping")
        kind = _string(raw.get("type"), f"{path}.type").strip().lower()
        mutator = PAYLOAD_MUTATORS.get(kind)
        if mutator is None and kind not in DELIVERY_MUTATIONS:
            supported = ", ".join(sorted(set(PAYLOAD_MUTATORS) | DELIVERY_MUTATIONS))
            raise ScenarioSpecError(
                f"{path}.type: unknown mutation {kind!r} (expected one of {supported})"
            )
        allowed = mutator.parameter_names if mutator is not None else frozenset()
        _mapping(raw, path, {"type", "params"} | allowed)
        nested = _mapping(raw.get("params", {}), f"{path}.params", allowed)
        index_limits = {
            "index": email_count,
            "target_index": None if identity_count is None else identity_count - 1,
        }
        params = dict(nested)
        for key, value in nested.items():
            _validate_mutation_parameter(key, value, f"{path}.params.{key}", index_limits)
        for key, value in raw.items():
            if key not in allowed:
                continue
            param_path = f"{path}.{key}"
            if key in params:
                raise ScenarioSpecError(
                    f"{param_path}: duplicate parameter also defined in params"
                )
            _validate_mutation_parameter(key, value, param_path, index_limits)
            params[key] = value
        return cls(type=kind, params=params)


def _validate_mutation_parameter(
    key: str, value: Any, path: str, index_limits: Mapping[str, Optional[int]]
) -> None:
    if key == "form" and (
        not isinstance(value, str) or value.upper() not in {"NFC", "NFD"}
    ):
        raise ScenarioSpecError(f"{path}: expected NFC or NFD")
    if key == "value":
        _string(value, path, allow_empty=True)
    if key in index_limits:
        index = _integer(value, path, minimum=0)
        limit = index_limits[key]
        if limit is not None:
            if key == "index":
                try:
                    email_count_after_update(index, limit)
                except ValueError as exc:
                    raise ScenarioSpecError(f"{path}: {exc}") from exc
            elif index > limit:
                raise ScenarioSpecError(f"{path}: expected an identity index from 0 to {limit}")
    if key == "field":
        field_path = _string(value, path)
        if field_path not in _REMOVABLE_FIELDS:
            supported = ", ".join(sorted(_REMOVABLE_FIELDS))
            raise ScenarioSpecError(
                f"{path}: unknown removable field {field_path!r} (expected one of {supported})"
            )


@dataclass(frozen=True)
class ScenarioStep:
    id: str
    at_seconds: float
    action: str
    identities: Optional[List[int]]
    mutations: List[MutationSpec]

    def target_indices(self, count: int) -> List[int]:
        if self.identities is None:
            return list(range(count))
        return list(self.identities)


@dataclass(frozen=True)
class IdentitySetSpec:
    count: int
    tenant_id: str = "default"
    groups: List[str] = field(default_factory=list)
    roles: List[str] = field(default_factory=list)
    credential_profile: CredentialProfile = CredentialProfile.KNOWN_PASSWORD


@dataclass(frozen=True)
class ScenarioSpec:
    version: int
    name: str
    seed: Union[int, str]
    identities: IdentitySetSpec
    steps: List[ScenarioStep]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ScenarioSpec":
        raw = _mapping(raw, "", {"version", "name", "seed", "identities", "steps"})
        version = raw.get("version")
        if type(version) is not int or version != SUPPORTED_VERSION:
            raise ScenarioSpecError(f"version: expected integer {SUPPORTED_VERSION}")

        seed = validate_seed(raw.get("seed"))

        name = _string(raw.get("name", "unnamed-scenario"), "name")
        identities = _parse_identities(raw.get("identities"))

        steps_raw = _list(raw.get("steps"), "steps")
        if not steps_raw:
            raise ScenarioSpecError("steps: expected at least one step")

        steps = []
        ids = set()
        for position, value in enumerate(steps_raw):
            path = f"steps[{position}]"
            step = _parse_step(value, path, position, identities.count)
            if step.id in ids:
                raise ScenarioSpecError(f"{path}.id: duplicate step id {step.id!r}")
            if steps and step.at_seconds < steps[-1].at_seconds:
                raise ScenarioSpecError(
                    f"{path}.at: must be at or after the previous step "
                    f"({steps[-1].at_seconds:g}s)"
                )
            ids.add(step.id)
            steps.append(step)

        return cls(version=version, name=name, seed=seed, identities=identities, steps=steps)


def _parse_identities(value: Any) -> IdentitySetSpec:
    path = "identities"
    raw = _mapping(
        value, path, {"count", "tenant_id", "groups", "roles", "credential_profile"}
    )
    count = _integer(raw.get("count"), f"{path}.count", minimum=1)
    tenant_id = _string(raw.get("tenant_id", "default"), f"{path}.tenant_id")
    profile = raw.get("credential_profile", CredentialProfile.KNOWN_PASSWORD.value)
    try:
        credential_profile = CredentialProfile(profile)
    except (TypeError, ValueError) as exc:
        profiles = ", ".join(item.value for item in CredentialProfile)
        raise ScenarioSpecError(
            f"{path}.credential_profile: expected one of {profiles}"
        ) from exc
    return IdentitySetSpec(
        count=count,
        tenant_id=tenant_id,
        groups=_strings(raw.get("groups", []), f"{path}.groups"),
        roles=_strings(raw.get("roles", []), f"{path}.roles"),
        credential_profile=credential_profile,
    )


def _parse_step(value: Any, path: str, position: int, count: int) -> ScenarioStep:
    raw = _mapping(value, path, {"id", "at", "action", "identities", "mutations"})
    step_id = _string(raw.get("id", f"step-{position}"), f"{path}.id")
    action = _string(raw.get("action"), f"{path}.action").strip().lower()
    actions = ("create", "update", "enable", "disable", "delete")
    if action not in actions:
        raise ScenarioSpecError(f"{path}.action: expected one of {', '.join(actions)}")
    try:
        at_seconds = parse_duration(raw.get("at", 0))
    except (OverflowError, ValueError) as exc:
        raise ScenarioSpecError(f"{path}.at: {exc}") from exc

    selection = raw.get("identities", "all")
    identities = None
    if selection != "all":
        identities = _parse_selection(selection, f"{path}.identities", count)
    return ScenarioStep(
        id=step_id,
        at_seconds=at_seconds,
        action=action,
        identities=identities,
        mutations=_parse_mutations(raw.get("mutations", []), f"{path}.mutations", count),
    )


def _parse_mutations(value: Any, path: str, count: int) -> List[MutationSpec]:
    mutations = []
    delivery_types = set()
    email_count = len(INITIAL_EMAIL_DOMAINS)
    for index, raw in enumerate(_list(value, path)):
        mutation_path = f"{path}[{index}]"
        mutation = MutationSpec.from_raw(
            raw, path=mutation_path, identity_count=count, email_count=email_count
        )
        if mutation.type in DELIVERY_MUTATIONS:
            if mutation.type in delivery_types:
                raise ScenarioSpecError(
                    f"{mutation_path}: duplicate delivery mutation {mutation.type!r}"
                )
            delivery_types.add(mutation.type)
        if mutation.type == "invalid_email":
            email_count = email_count_after_update(mutation.params.get("index", 0), email_count)
        elif (
            mutation.type == "missing_required_field"
            and mutation.params.get("field") == "emails"
        ):
            email_count = 0
        mutations.append(mutation)
    return mutations


def _parse_selection(value: Any, path: str, count: int) -> List[int]:
    if not isinstance(value, list) or not value:
        raise ScenarioSpecError(f"{path}: expected 'all' or a non-empty list of identity indices")
    indices = []
    seen = set()
    for position, value in enumerate(value):
        index_path = f"{path}[{position}]"
        index = _integer(value, index_path, minimum=0)
        if index >= count:
            raise ScenarioSpecError(f"{index_path}: expected an identity index from 0 to {count - 1}")
        if index in seen:
            raise ScenarioSpecError(f"{index_path}: duplicate identity index {index}")
        seen.add(index)
        indices.append(index)
    return indices


def _mapping(value: Any, path: str, allowed: AbstractSet[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ScenarioSpecError(f"{path or 'scenario'}: expected a mapping")
    for key in value:
        if not isinstance(key, str):
            raise ScenarioSpecError(f"{path or 'scenario'}: field names must be strings")
        if key not in allowed:
            field_path = f"{path}.{key}" if path else key
            raise ScenarioSpecError(f"{field_path}: unknown field")
    return value


def _string(value: Any, path: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        description = "a string" if allow_empty else "a non-empty string"
        raise ScenarioSpecError(f"{path}: expected {description}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ScenarioSpecError(f"{path}: expected valid UTF-8 text") from exc
    return value


def validate_seed(value: Any) -> Union[int, str]:
    """Validate the seed shared by YAML scenarios and runtime overrides."""
    if type(value) is int:
        try:
            str(value)
        except ValueError as exc:
            raise ScenarioSpecError("seed: integer is too large to serialize") from exc
        return value
    if not isinstance(value, str) or not value.strip():
        raise ScenarioSpecError("seed: expected an integer or a non-empty string")
    return _string(value, "seed")


def _integer(value: Any, path: str, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise ScenarioSpecError(f"{path}: expected an integer >= {minimum}")
    return value


def _list(value: Any, path: str) -> List[Any]:
    if not isinstance(value, list):
        raise ScenarioSpecError(f"{path}: expected a list")
    return value


def _strings(value: Any, path: str) -> List[str]:
    return [_string(item, f"{path}[{index}]") for index, item in enumerate(_list(value, path))]


def load_scenario(source: Union[str, Path, Mapping[str, Any]]) -> ScenarioSpec:
    """Load a scenario from a mapping, YAML text, or YAML file path."""
    if isinstance(source, Mapping):
        return ScenarioSpec.from_dict(source)

    if isinstance(source, Path):
        return _load_scenario_file(source)

    if isinstance(source, str):
        if "\n" not in source and "\r" not in source and os.path.exists(source):
            return _load_scenario_file(Path(source))
        return ScenarioSpec.from_dict(_load_yaml(source))

    raise ScenarioSpecError("scenario must be a path, YAML string, or mapping")


def _load_scenario_file(path: Path) -> ScenarioSpec:
    return _load_yaml_file(path, "scenario", ScenarioSpec.from_dict)


def _load_yaml_file(path: Path, label: str, parse: Callable[[Any], _T]) -> _T:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else str(exc)
        raise ScenarioSpecError(f"{path}: cannot read {label} ({reason})") from exc
    try:
        return parse(_load_yaml(text))
    except ScenarioSpecError as exc:
        raise ScenarioSpecError(f"{path}: {exc}") from exc


def _load_yaml(text: str) -> Any:
    try:
        import yaml
    except ImportError as exc:
        raise ScenarioSpecError("PyYAML is required to load YAML scenarios") from exc

    class ScenarioLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            if isinstance(node, yaml.MappingNode):
                keys = set()
                for key_node, _ in node.value:
                    if key_node.tag != "tag:yaml.org,2002:str":
                        raise yaml.constructor.ConstructorError(
                            None, None, "expected a string mapping key", key_node.start_mark
                        )
                    key = key_node.value
                    if key in keys:
                        raise yaml.constructor.ConstructorError(
                            None, None, f"duplicate key {key!r}", key_node.start_mark
                        )
                    keys.add(key)
            return super().construct_mapping(node, deep=deep)

    try:
        return yaml.load(text, Loader=ScenarioLoader)
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError) as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        detail = getattr(exc, "problem", None) or str(exc)
        raise ScenarioSpecError(f"invalid YAML{location}: {detail}") from exc
