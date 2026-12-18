"""A missing required property names what it takes."""

from __future__ import annotations

from rinari.tools.native.verify import verify_tools
from rinari.tools.schema import validate_against


def test_a_missing_enum_property_lists_its_values() -> None:
    # Seen with a small model: verify.record without `result`, retried as is.
    [record] = [tool for tool in verify_tools() if tool.name == "verify.record"]
    errors = validate_against(record.input_schema, {"kind": "test", "summary": "3/3 pass"})
    assert errors == [
        "$: missing required property 'result' (one of: passed, failed, error, skipped)"
    ]


def test_a_missing_plain_property_names_its_type() -> None:
    schema = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
    assert validate_against(schema, {}) == ["$: missing required property 'path' (string)"]


# -- 2026-12 tool review: A1, A2, A7, A9 -------------------------------------------


def _fs_patch():
    from rinari.tools.native.fs import filesystem_tools

    return next(tool for tool in filesystem_tools() if tool.name == "fs.patch")


def test_half_a_form_says_what_arrived_and_what_that_form_still_needs() -> None:
    """A1: «(got none)» with fields sent had a model repeat the call three times."""
    schema = _fs_patch().input_schema
    assert validate_against(schema, {"path": "a.txt", "new_string": "b"}) == [
        "$: provide exactly one of: path + old_string + new_string | files; received "
        "new_string, path; path + old_string + new_string still needs old_string"
    ]
    assert validate_against(schema, {"replace_all": True}) == [
        "$: provide exactly one of: path + old_string + new_string | files; received "
        "replace_all, which starts none of them"
    ]
    assert validate_against(schema, {}) == [
        "$: provide exactly one of: path + old_string + new_string | files (got none)"
    ]


def test_fs_patch_describes_each_field_and_points_a_whole_file_to_fs_write() -> None:
    """A2: one fs.patch call in four took a wrong shape."""
    tool = _fs_patch()
    properties = tool.input_schema["properties"]
    for key in ("path", "old_string", "new_string", "replace_all"):
        assert properties[key].get("description"), key
    assert "fs.write" in tool.description


def test_a_length_limit_says_the_numbers() -> None:
    """A7: «string exceeds maxLength» did not say by how much."""
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 3, "maxLength": 5},
            "tags": {"type": "array", "maxItems": 2},
        },
    }
    assert validate_against(schema, {"name": "abcdefg"}) == ["$.name: has 7 characters; maximum 5"]
    assert validate_against(schema, {"name": "ab"}) == ["$.name: has 2 characters; minimum 3"]
    assert validate_against(schema, {"tags": [1, 2, 3]}) == ["$.tags: has 3 items; maximum 2"]


def test_a_number_where_text_goes_becomes_its_text() -> None:
    """A9: nothing is lost, so it is not refused."""
    from rinari.tools.schema import coerce_types

    schema = {
        "type": "object",
        "properties": {"line": {"type": "string"}, "ratio": {"type": "string"}},
    }
    value, notes = coerce_types(schema, {"line": 12, "ratio": 1.5})
    assert value == {"line": "12", "ratio": "1.5"}
    assert notes == [
        "used line as text (received it as a number)",
        "used ratio as text (received it as a number)",
    ]
    assert validate_against(schema, value) == []
    # A boolean is not a number here, and other types are left as they are.
    assert coerce_types({"type": "string"}, True) == (True, [])
    assert coerce_types({"type": "integer"}, 3) == (3, [])
