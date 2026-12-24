"""Tag rules (requirements F4 to F9).

Pure functions over the output of `terraform show -json <plan>`: no network,
AWS or AI, so the same plan always gives the same result.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

AWS_PROVIDER = "hashicorp/aws"
AWSCC_PROVIDER = "hashicorp/awscc"
_INDEX = re.compile(r'\[(?:"(?:[^"\\]|\\.)*"|\d+)\]')


class PlanError(ValueError):
    """The plan cannot be trusted, so no result may be given."""


class Status(str, Enum):
    COVERED = "covered"
    MISSING = "missing"    # blocks; safe to fix by adding the tag
    CONFLICT = "conflict"  # blocks; a person decides, never overwritten (F8)
    UNKNOWN = "unknown"    # warning; value only known after deploy (F7)
    SKIPPED = "skipped"    # cannot be tagged (F7)


BLOCKING = frozenset({Status.MISSING, Status.CONFLICT})


@dataclass(frozen=True)
class ExpectedTag:
    key: str
    value: str

    def __post_init__(self) -> None:
        for name, text, limit in (("key", self.key, 128), ("value", self.value, 256)):
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"expected tag {name} is empty")
            if text != text.strip():
                raise ValueError(f"expected tag {name} has leading or trailing spaces")
            if len(text) > limit:
                raise ValueError(f"expected tag {name} is longer than {limit} characters")


@dataclass(frozen=True)
class Finding:
    address: str
    type: str
    status: Status
    reason: str
    actual: Optional[str] = None
    lost: bool = False  # the resource carries the expected tag today

    def to_dict(self) -> dict[str, Any]:
        return {
            "address": self.address, "type": self.type, "status": self.status.value,
            "reason": self.reason, "actual": self.actual, "lost": self.lost,
        }


@dataclass(frozen=True)
class Report:
    expected: ExpectedTag
    findings: tuple[Finding, ...]
    warnings: tuple[str, ...] = ()

    def with_status(self, *statuses: Status) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.status in statuses)

    @property
    def result(self) -> str:
        if self.with_status(*BLOCKING):
            return "fail"
        return "warn" if self.warnings or self.with_status(Status.UNKNOWN) else "pass"

    def to_dict(self) -> dict[str, Any]:
        return {
            "result": self.result,
            "expected": {"key": self.expected.key, "value": self.expected.value},
            "counts": {s.value: len(self.with_status(s)) for s in Status},
            "warnings": list(self.warnings),
            "findings": [f.to_dict() for f in self.findings],
        }


def evaluate(plan: Any, expected: ExpectedTag) -> Report:
    """Check every resource the plan creates, updates or replaces."""
    changes = _validate(plan)
    defaults = _DefaultTags(plan, changes)
    findings = [
        _check(rc, expected, defaults)
        for rc in changes
        if rc.get("mode") == "managed" and _is_write(rc) and _provider(rc) is not None
    ]
    warnings = []
    if plan.get("complete") is False:
        warnings.append("The plan is partial, so some resources were not checked.")
    return Report(expected, tuple(sorted(findings, key=lambda f: f.address)), tuple(warnings))


def _validate(plan: Any) -> list[dict]:
    if not isinstance(plan, dict):
        raise PlanError("plan is not a JSON object")
    version = plan.get("format_version")
    if not isinstance(version, str) or version.split(".")[0] != "1":
        raise PlanError(f"unsupported plan format_version: {version!r}")
    if plan.get("errored"):
        raise PlanError("terraform plan ended with an error")
    # State JSON also has a format_version; without this it would look like a pass.
    if "planned_values" not in plan:
        raise PlanError("this is not plan output; use `terraform show -json <planfile>`")
    changes = plan.get("resource_changes") or []
    if not isinstance(changes, list):
        raise PlanError("resource_changes is not a list")
    for rc in changes:
        if not (isinstance(rc, dict) and isinstance(rc.get("address"), str)
                and isinstance(rc.get("type"), str)
                and isinstance(rc.get("change"), dict)
                and isinstance(rc["change"].get("actions"), list)):
            raise PlanError("resource_changes has a malformed entry")
    return changes


def _is_write(rc: dict) -> bool:
    return bool({"create", "update"} & set(rc["change"]["actions"]))


def _provider(rc: dict) -> Optional[str]:
    name = rc.get("provider_name") or ""
    for known in (AWS_PROVIDER, AWSCC_PROVIDER):
        if name == known or name.endswith("/" + known):
            return known
    return None


def _check(rc: dict, expected: ExpectedTag, defaults: "_DefaultTags") -> Finding:
    change = rc["change"]
    before, after = _obj(change.get("before")), _obj(change.get("after"))
    unknown = change.get("after_unknown")
    if unknown is True:
        return _finding(rc, Status.UNKNOWN, "All values are unknown until deploy.")
    unknown = _obj(unknown)

    if _provider(rc) == AWSCC_PROVIDER:
        return _finding(rc, Status.UNKNOWN, "The awscc provider is not supported yet, so this was not checked.")
    if rc["type"] == "aws_autoscaling_group":
        return _check_asg(rc, before, after, unknown, expected)

    present = after.keys() | unknown.keys()
    attr = next((a for a in ("tags_all", "tags") if a in present), None)
    if attr is None:
        return _finding(rc, Status.SKIPPED, "This resource type cannot be tagged.")

    lost = _obj(before.get(attr)).get(expected.key) == expected.value
    hidden = _is_sensitive(change, attr, expected.key) or _is_sensitive(change, "tags", expected.key)

    # The resource's own tags win over provider defaults, so they can settle it
    # even while the merged tags_all is unknown.
    for source in (attr, "tags"):
        value = _obj(after.get(source)).get(expected.key)
        if value not in (None, ""):
            return _judge(rc, value, expected, lost, hidden)

    own_unknown = _key_unknown(unknown.get("tags"), expected.key)
    if own_unknown or (_key_unknown(unknown.get(attr), expected.key)
                       and not (attr == "tags_all" and defaults.are_known(rc))):
        return _finding(rc, Status.UNKNOWN, "The tags are unknown until deploy.", lost=lost)
    return _missing(rc, expected, lost)


def _check_asg(rc: dict, before: dict, after: dict, unknown: dict, expected: ExpectedTag) -> Finding:
    """Auto Scaling groups use `tag` blocks and do not inherit default_tags."""
    def blocks(obj: dict) -> list[dict]:
        return [b for b in (obj.get("tag") or []) if isinstance(b, dict)]

    lost = any(b.get("key") == expected.key and b.get("value") == expected.value
               and b.get("propagate_at_launch") is True for b in blocks(before))
    hidden = bool(_obj(rc["change"].get("after_sensitive")).get("tag"))
    unknown_blocks = unknown.get("tag")
    match = next((b for b in blocks(after) if b.get("key") == expected.key), None)
    if match is not None and match.get("value") not in (None, ""):
        if match["value"] == expected.value and match.get("propagate_at_launch") is False:
            return _finding(rc, Status.MISSING,
                            "The tag is on the group but not passed to its instances. "
                            "Set propagate_at_launch = true.", lost=lost)
        if match["value"] == expected.value and match.get("propagate_at_launch") is None:
            return _finding(rc, Status.UNKNOWN, "propagate_at_launch is unknown until deploy.", lost=lost)
        return _judge(rc, match["value"], expected, lost, hidden)
    if unknown_blocks is True or (isinstance(unknown_blocks, list) and any(
            b is True or (isinstance(b, dict) and (b.get("key") is True or (
                b.get("value") is True and i < len(after.get("tag") or [])
                and _obj(after["tag"][i]).get("key") == expected.key)))
            for i, b in enumerate(unknown_blocks))):
        return _finding(rc, Status.UNKNOWN, "The tag blocks are unknown until deploy.", lost=lost)
    return _finding(rc, Status.MISSING,
                    f"Auto Scaling groups do not inherit provider default tags. "
                    f"Add a tag block for {expected.key} with propagate_at_launch = true.", lost=lost)


def _judge(rc: dict, value: Any, expected: ExpectedTag, lost: bool, hidden: bool) -> Finding:
    if value == expected.value:
        return _finding(rc, Status.COVERED, "The expected tag is present.",
                        actual=None if hidden else value)
    return _finding(rc, Status.CONFLICT,
                    f"{expected.key} already has a different value. A person must decide which one to keep.",
                    actual=None if hidden else str(value), lost=lost)


def _missing(rc: dict, expected: ExpectedTag, lost: bool) -> Finding:
    reason = (f"This change removes the {expected.key} tag." if lost
              else f"The {expected.key} tag is missing.")
    return _finding(rc, Status.MISSING, reason, lost=lost)


def _finding(rc: dict, status: Status, reason: str, **extra: Any) -> Finding:
    return Finding(rc["address"], rc["type"], status, reason, **extra)


class _DefaultTags:
    """Tells a missing tag from one that really is unknown.

    When a resource ends up with no tags at all, the AWS provider reports
    tags_all as "known after apply", exactly as it does when default_tags
    depend on a resource that does not exist yet. If the default tags are known
    at plan time, only the first case is possible.
    """

    def __init__(self, plan: dict, changes: list[dict]) -> None:
        config = _obj(plan.get("configuration"))
        self._providers = _obj(config.get("provider_config"))
        self._keys: dict[tuple[str, str, str], str] = {}
        self._index(_obj(config.get("root_module")), "")
        # A provider that resolved tags_all for one resource has known defaults.
        self._proven = {
            self._key(rc) for rc in changes
            if _is_write(rc) and _provider(rc) == AWS_PROVIDER
            and isinstance(_obj(rc["change"].get("after")).get("tags_all"), dict)
            and not _any_true(_obj(rc["change"].get("after_unknown")).get("tags_all"))
        } - {None}

    def are_known(self, rc: dict) -> bool:
        key = self._key(rc)
        if key is None:
            return False
        if key in self._proven:
            return True
        if key not in self._providers:
            # No provider block means no default_tags; a module-scoped key is unclear.
            return ":" not in key
        provider = _obj(self._providers[key])
        blocks = _obj(provider.get("expressions")).get("default_tags")
        if not blocks:
            return True
        in_root = not provider.get("module_address")
        for block in blocks if isinstance(blocks, list) else [blocks]:
            refs = _obj(_obj(block).get("tags")).get("references") or []
            # Root variables are always known at plan time. Anything else might not be.
            if any(not (in_root and ref.startswith("var.")) for ref in refs):
                return False
        return True

    def _key(self, rc: dict) -> Optional[str]:
        module = _INDEX.sub("", rc.get("module_address") or "")
        return self._keys.get((module, rc["type"], rc.get("name", "")))

    def _index(self, module: dict, path: str) -> None:
        for res in module.get("resources") or []:
            if res.get("mode") == "managed" and res.get("provider_config_key"):
                self._keys[(path, res.get("type", ""), res.get("name", ""))] = res["provider_config_key"]
        for name, call in _obj(module.get("module_calls")).items():
            child = f"{path}.module.{name}" if path else f"module.{name}"
            self._index(_obj(_obj(call).get("module")), child)


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _key_unknown(marker: Any, key: str) -> bool:
    return marker is True or (isinstance(marker, dict) and marker.get(key) is True)


def _any_true(marker: Any) -> bool:
    return marker is True or (isinstance(marker, dict) and any(v is True for v in marker.values()))


def _is_sensitive(change: dict, attr: str, key: str) -> bool:
    return _key_unknown(_obj(change.get("after_sensitive")).get(attr), key)
