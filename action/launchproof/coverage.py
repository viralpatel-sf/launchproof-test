"""Warns about things AWS creates from a resource, which may not get its tag:
server disks, launch template disks and ECS tasks.

These are warnings only. The plan can't always prove that the tag is missing there.
"""
from __future__ import annotations

import re
from typing import Any, Callable

_UNSAFE = re.compile(r'[^A-Za-z0-9_.\[\]"-]')  # for_each keys can hold anything, such as a mention
MAX_NAMED = 5


def warnings(changes: list[dict], key: str, value: str, default_may_cover: Callable[[dict], bool]) -> list[str]:
    """`changes` are the AWS provider resources that the plan creates or updates."""
    disks, templates, services = [], [], []
    for rc in changes:
        after = _obj(rc["change"].get("after"))
        unknown = _obj(rc["change"].get("after_unknown"))
        if rc["type"] == "aws_instance":
            if _own_tag_only(rc, after, key, value, default_may_cover) and not _disks_tagged(after, unknown, key, value):
                disks.append(rc["address"])
        elif rc["type"] == "aws_launch_template":
            if unknown.get("tag_specifications") is not True and not _template_tags_disks(after, unknown, key, value):
                templates.append(rc["address"])
        elif rc["type"] == "aws_ecs_service":
            if unknown.get("propagate_tags") is not True and after.get("propagate_tags") not in ("SERVICE", "TASK_DEFINITION"):
                services.append(rc["address"])
    return [f"{text} Affected: {_named(found)}" for found, text in (
        (disks, f"The server has the {key} tag, but its disks may not. Add it to volume_tags."),
        (templates, f"Disks started from this launch template may not get the {key} tag. "
                    'Add a tag_specifications block with resource_type = "volume".'),
        (services, f"Tasks of this ECS service will not get the {key} tag. "
                   'Set propagate_tags to "SERVICE" or "TASK_DEFINITION".'),
    ) if found]


def _own_tag_only(rc: dict, after: dict, key: str, value: str, default_may_cover: Callable[[dict], bool]) -> bool:
    # Provider default_tags reach the disks too, so only a tag written on the server itself can miss them.
    return _obj(after.get("tags")).get(key) == value and not default_may_cover(rc)


def _disks_tagged(after: dict, unknown: dict, key: str, value: str) -> bool:
    if _obj(after.get("volume_tags")).get(key) == value or _obj(unknown.get("volume_tags")).get(key) is True:
        return True
    root = _blocks(after.get("root_block_device"))
    return bool(root) and all(
        any(_obj(disk.get(attr)).get(key) == value for attr in ("tags_all", "tags"))
        for disk in root + _blocks(after.get("ebs_block_device")))


def _template_tags_disks(after: dict, unknown: dict, key: str, value: str) -> bool:
    markers = unknown.get("tag_specifications")
    if isinstance(markers, list) and any(m is True or _obj(m).get("tags") is True for m in markers):
        return True  # known only after deploy
    return any(spec.get("resource_type") == "volume" and _obj(spec.get("tags")).get(key) == value
               for spec in _blocks(after.get("tag_specifications")))


def _named(addresses: list[str]) -> str:
    shown = ", ".join(_UNSAFE.sub("?", a)[:120] for a in sorted(addresses)[:MAX_NAMED])
    more = len(addresses) - MAX_NAMED
    return shown + (f" and {more} more." if more > 0 else ".")


def _blocks(value: Any) -> list[dict]:
    return [b for b in value if isinstance(b, dict)] if isinstance(value, list) else []


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}
