"""Canonical project-state boundary for Components V2 designs.

Validation is deliberately stricter than a type whitelist: it enforces the
Discord composition rules for the subset ScriptPlayground's exporter supports
(Action Rows hold at most five buttons or exactly one select; interactive
components carry a custom_id; selects carry 1-25 options; Channel Selects
advertise known channel types).
"""
from __future__ import annotations

from scriptplayground.components.schema import (
    ACTION_ROW,
    BUILDER_SUPPORTED_TYPES,
    BUTTON,
    CHANNEL_TYPES,
    MESSAGE_SELECT_TYPES,
    SECTION,
    SELECT_OPTIONS_MAX,
    SELECT_OPTIONS_MIN,
    TEXT_DISPLAY,
    THUMBNAIL,
)

COMPONENT_TYPES = BUILDER_SUPPORTED_TYPES  # historical name


def validate_project(project: object) -> dict:
    if not isinstance(project, dict):
        raise TypeError("project must be an object")
    if project.get("version") != 1:
        raise ValueError("project.version must be 1")
    tree = project.get("tree")
    if not isinstance(tree, list) or not tree:
        raise ValueError("project.tree must be a non-empty array")
    for index, node in enumerate(tree):
        _validate_node(node, f"project.tree[{index}]")
    return project


def _validate_node(node: object, path: str) -> None:
    if not isinstance(node, dict):
        raise TypeError(f"{path} must be an object")
    kind = node.get("type")
    if not isinstance(kind, int) or kind not in BUILDER_SUPPORTED_TYPES:
        raise ValueError(f"{path}.type is not a supported component type")
    if kind == ACTION_ROW:
        _validate_action_row(node, path)
    elif kind == SECTION:
        _validate_section(node, path)
    else:
        _validate_custom_id(node, path)
        if kind in MESSAGE_SELECT_TYPES:
            _validate_select(node, path)
    children = node.get("components")
    if children is not None:
        if not isinstance(children, list):
            raise ValueError(f"{path}.components must be an array")
        for index, child in enumerate(children):
            _validate_node(child, f"{path}.components[{index}]")
    items = node.get("items")
    if items is not None and not isinstance(items, list):
        raise ValueError(f"{path}.items must be an array")
    if isinstance(items, list) and any(not isinstance(item, dict) for item in items):
        raise TypeError(f"{path}.items must contain objects")
    accessory = node.get("accessory")
    if accessory is not None:
        _validate_node(accessory, f"{path}.accessory")


def _validate_action_row(node: dict, path: str) -> None:
    children = node.get("components") or []
    if not children:
        raise ValueError(f"{path} must contain at least one component")
    kinds = [child.get("type") if isinstance(child, dict) else None for child in children]
    if any(kind in MESSAGE_SELECT_TYPES for kind in kinds):
        if len(children) != 1:
            raise ValueError(f"{path} containing a select must contain exactly one component")
        for child in children:
            _validate_node(child, f"{path}.components")
        return
    if any(kind != BUTTON for kind in kinds):
        raise ValueError(f"{path} may contain buttons or exactly one select component")
    if len(children) > 5:
        raise ValueError(f"{path} may contain at most five buttons")
    for index, child in enumerate(children):
        _validate_node(child, f"{path}.components[{index}]")


def _validate_section(node: dict, path: str) -> None:
    children = node.get("components") or []
    if not children:
        raise ValueError(f"{path} must contain at least one text display component")
    if len(children) > 3:
        raise ValueError(f"{path} may contain at most three text display components")
    if any(not isinstance(child, dict) or child.get("type") != TEXT_DISPLAY for child in children):
        raise ValueError(f"{path} may contain only text display components")
    accessory = node.get("accessory")
    if accessory is not None:
        if not isinstance(accessory, dict):
            raise TypeError(f"{path}.accessory must be an object")
        if accessory.get("type") not in (THUMBNAIL, BUTTON):
            raise ValueError(f"{path}.accessory must be a thumbnail or a button")


def _validate_custom_id(node: dict, path: str) -> None:
    kind = node.get("type")
    if kind == BUTTON:
        if not node.get("url") and not node.get("custom_id"):
            raise ValueError(f"{path} button needs a custom_id or a url")
    elif kind in MESSAGE_SELECT_TYPES and not node.get("custom_id"):
        raise ValueError(f"{path} requires a custom_id")


def _validate_select(node: dict, path: str) -> None:
    _validate_custom_id(node, path)
    options = node.get("options")
    if options is not None and (not isinstance(options, list)
                                or not SELECT_OPTIONS_MIN <= len(options) <= SELECT_OPTIONS_MAX):
        raise ValueError(
            f"{path}.options must contain between {SELECT_OPTIONS_MIN} and {SELECT_OPTIONS_MAX} entries"
        )
    channel_types = node.get("channel_types")
    if channel_types is not None and (not isinstance(channel_types, list)
                                      or any(kind not in CHANNEL_TYPES for kind in channel_types)):
        raise ValueError(f"{path}.channel_types contains an unknown channel type")
