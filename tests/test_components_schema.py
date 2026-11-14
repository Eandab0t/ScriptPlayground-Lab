"""Components V2 schema validation: select types, Action Row rules, custom_id."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from project_state import validate_project


def test_select_types_five_through_eight_validate_and_codegen():
    import bridge

    for select_type in (5, 6, 7, 8):
        project = {"version": 1, "tree": [{"type": 1, "components": [
            {"type": select_type, "custom_id": f"pick_{select_type}"}]}]}
        assert validate_project(project) is project
        code = bridge.design_to_code(project)
        assert "Select" in code


def test_action_row_holds_at_most_five_buttons():
    five_buttons = {"version": 1, "tree": [{"type": 1, "components": [
        {"type": 2, "custom_id": f"b{index}"} for index in range(5)]}]}
    assert validate_project(five_buttons) is five_buttons

    six_buttons = {"version": 1, "tree": [{"type": 1, "components": [
        {"type": 2, "custom_id": f"b{index}"} for index in range(6)]}]}
    try:
        validate_project(six_buttons)
        raise AssertionError("six buttons were accepted")
    except ValueError:
        pass


def test_action_row_rejects_select_plus_button():
    select_plus_button = {"version": 1, "tree": [{"type": 1, "components": [
        {"type": 8, "custom_id": "c"}, {"type": 2, "custom_id": "b"}]}]}
    try:
        validate_project(select_plus_button)
        raise AssertionError("select + button row was accepted")
    except ValueError:
        pass


def test_interactive_components_need_custom_id():
    button_without_id = {"version": 1, "tree": [{"type": 2}]}
    try:
        validate_project(button_without_id)
        raise AssertionError("button without custom_id/url was accepted")
    except ValueError:
        pass

    select_without_id = {"version": 1, "tree": [{"type": 1, "components": [{"type": 8}]}]}
    try:
        validate_project(select_without_id)
        raise AssertionError("select without custom_id was accepted")
    except ValueError:
        pass


def test_unknown_channel_types_are_rejected():
    unknown = {"version": 1, "tree": [{"type": 1, "components": [
        {"type": 8, "custom_id": "c", "channel_types": [99]}]}]}
    try:
        validate_project(unknown)
        raise AssertionError("unknown channel type was accepted")
    except ValueError:
        pass


def test_string_select_options_bounded():
    too_many = {"version": 1, "tree": [{"type": 1, "components": [
        {"type": 3, "custom_id": "s", "options": [
            {"label": f"o{index}", "value": f"v{index}"} for index in range(26)]}]}]}
    try:
        validate_project(too_many)
        raise AssertionError("26 options were accepted")
    except ValueError:
        pass
