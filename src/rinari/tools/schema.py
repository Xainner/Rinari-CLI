"""Minimal JSON Schema validation for tool inputs.

Covers the subset Rinari's native tools use: type (object/array/string/
integer/number/boolean), properties, required, additionalProperties,
items, enum, minimum, maximum. Returning structured error strings keeps
the Tool Runtime free of a heavyweight dependency while remaining strict
enough for model-supplied arguments.
"""

from __future__ import annotations

import difflib
import json
import math
import re
from typing import Any

_TYPE_NAMES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
    "null": type(None),
}


_COMBINATOR_LABELS = {
    "oneOf": "Provide exactly one of",
    "anyOf": "Provide at least one of",
    "allOf": "Satisfy all of",
}


def wire_input_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """The schema sent to a model provider, without weakening Rinari.

    Combinators next to `properties` do not survive every backend: Anthropic
    rejects them at the root, and llama.cpp's grammar builder handles them
    before their sibling properties, so the model can only emit `{}`. The
    wire copy drops them and says the requirement in the description;
    ToolRuntime still validates arguments against the original schema.
    Nested object nodes with their own properties get the same treatment;
    a plain type union (`oneOf` of types, no properties) is kept.
    """
    return _project(schema, root=True)


def _project(schema: Any, *, root: bool = False) -> Any:
    if not isinstance(schema, dict):
        return schema
    wire = dict(schema)
    # Limits some backends drop or models skip (F20, F39): said in words too,
    # for any tool (plan 0.4.0 v2, V2-14).
    said = []
    if isinstance(wire.get("maxLength"), int):
        said.append(f"At most {wire['maxLength']} characters.")
    enum = wire.get("enum")
    if isinstance(enum, list) and 1 < len(enum) <= 12 and all(isinstance(v, str) for v in enum):
        said.append("One of: " + ", ".join(enum) + ".")
    if said:
        existing = wire.get("description")
        text = existing.strip() if isinstance(existing, str) else ""
        missing = [s for s in said if s not in text]
        if missing:
            wire["description"] = " ".join([text, *missing]).strip()
    if isinstance(wire.get("properties"), dict):
        wire["properties"] = {key: _project(sub) for key, sub in wire["properties"].items()}
    if isinstance(wire.get("items"), dict):
        wire["items"] = _project(wire["items"])
    if not (root or isinstance(wire.get("properties"), dict)):
        return wire
    notes: list[str] = []
    for keyword, label in _COMBINATOR_LABELS.items():
        clauses = wire.pop(keyword, None)
        if not isinstance(clauses, list):
            continue
        alternatives = _required_alternatives(clauses)
        if alternatives is not None:
            notes.append(f"{label}: " + "; ".join(alternatives) + ".")
            _say_alternatives(wire, keyword, alternatives)
        else:
            notes.append(f"{label} the alternatives defined by Rinari validation.")
    if notes:
        existing = wire.get("description")
        prefix = f"{existing.strip()} " if isinstance(existing, str) and existing.strip() else ""
        wire["description"] = prefix + " ".join(notes)
    return wire


def _say_alternatives(wire: dict[str, Any], keyword: str, alternatives: list[str]) -> None:
    """Alternatives of one key each (`command` or `argv`), said on each key.

    A model reads the properties, not the schema's own description: with the
    combinator gone it saw no key as needed and sent `{}`. Nothing is made
    `required`, so a strict backend still accepts either alternative.
    """
    properties = wire.get("properties")
    if keyword not in ("oneOf", "anyOf") or not isinstance(properties, dict):
        return
    if len(alternatives) < 2 or any(" + " in key or key not in properties for key in alternatives):
        return
    for key in alternatives:
        others = " or ".join(other for other in alternatives if other != key)
        hint = f"Required unless {others} is given" + (
            "; never both." if keyword == "oneOf" else "."
        )
        sub = properties[key]
        if not isinstance(sub, dict):
            continue
        existing = sub.get("description")
        text = existing.strip() if isinstance(existing, str) else ""
        if hint not in text:
            properties[key] = {**sub, "description": " ".join([text, hint]).strip()}


def _required_alternatives(clauses: list[Any]) -> list[str] | None:
    """`["command", "argv"]` for clauses that only list required keys."""
    alternatives: list[str] = []
    for clause in clauses:
        required = clause.get("required") if isinstance(clause, dict) else None
        if not (isinstance(required, list) and all(isinstance(i, str) for i in required)):
            return None
        alternatives.append(" + ".join(required))
    return alternatives


_TYPE_EXAMPLES = {
    "array": '["a", "b"]',
    "object": '{"key": "value"}',
    "boolean": "true",
    "integer": "3",
    "number": "1.5",
}


def coerce_types(schema: Any, value: Any, path: str = "$") -> tuple[Any, list[str]]:
    """Values a model sent as text that have exactly one typed meaning.

    Quantized and smaller models often send `"[\"a\"]"` for a list, `"True"`
    for a boolean or `"3"` for a number. Each one cost a round trip. Only a
    string whose declared type is a single non-string type is touched, and
    only when it parses to exactly that type; anything else is left for
    validation to reject. A number where text goes becomes its text: nothing
    is lost (A9). Returns the value and one note per conversion.
    """
    notes: list[str] = []
    if not isinstance(schema, dict):
        return value, notes
    expected = schema.get("type")
    if isinstance(value, str) and isinstance(expected, str) and expected != "string":
        converted = _parse_as(expected, value)
        if converted is not _NO_VALUE:
            notes.append(f"used {path[2:] or 'value'} as {expected} (received it as text)")
            value = converted
    elif (
        expected == "string"
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    ):
        value = json.dumps(value)
        notes.append(f"used {path[2:] or 'value'} as text (received it as a number)")
    if isinstance(value, dict) and isinstance(schema.get("properties"), dict):
        rewritten = dict(value)
        for key, sub in schema["properties"].items():
            if key in rewritten:
                rewritten[key], inner = coerce_types(sub, rewritten[key], f"{path}.{key}")
                notes.extend(inner)
        value = rewritten
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        items = []
        for index, item in enumerate(value):
            item, inner = coerce_types(schema["items"], item, f"{path}[{index}]")
            items.append(item)
            notes.extend(inner)
        value = items
    return value, notes


_NO_VALUE = object()


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def drop_empty_optionals(schema: Any, value: Any) -> tuple[Any, list[str]]:
    """Optional text arguments a model sent empty count as absent.

    Strict structured outputs (OpenAI's among them) make a model send every
    declared key, so optional ones arrive as `""`. Read
    as values they changed the call: `expected_hash: ""` turned a new file
    into a conflict, and `path: ""` beside `files` made fs.patch see two
    forms at once (plan 0.4.0 v2, V2-8). Driven by the schema, for any tool:
    a key required at the top level is never touched; a key required only by
    one `oneOf`/`anyOf` alternative is dropped when it is empty and another
    alternative is fully given with real values.

    Only a property the contract itself declares is an optional argument. The
    keys of an open map (`env`, `headers`, `body_json`, the `arguments` a tool
    forwards) are the user's data, where `""` is a value (an empty variable,
    an empty field): they pass as sent, as an object or as JSON text.
    """
    if not isinstance(schema, dict) or not isinstance(value, dict):
        return value, []
    required = set(schema.get("required") or ())
    clauses = [
        clause
        for key in ("oneOf", "anyOf", "allOf")
        for clause in schema.get(key) or ()
        if isinstance(clause, dict)
    ]
    branches = [
        set(clause.get("required") or ())
        for key in ("oneOf", "anyOf")
        for clause in schema.get(key) or ()
        if isinstance(clause, dict)
    ]
    properties = dict(schema["properties"]) if isinstance(schema.get("properties"), dict) else {}
    for clause in clauses:
        for key, sub in (clause.get("properties") or {}).items():
            properties.setdefault(key, sub)
    satisfied = [b for b in branches if b and all(not _empty(value.get(k, None)) for k in b)]
    in_branch = set().union(*branches) if branches else set()
    keep = set().union(*satisfied) if satisfied else set()
    result, dropped = dict(value), []
    for key, item in value.items():
        # Only empty text: a `null` in a typed field stays invalid (the
        # contract of test_builtin_tool_validation), and `[]`/`{}` are values.
        if key in required or item != "" or key not in properties:
            continue
        if key in in_branch and (not satisfied or key in keep):
            continue  # its own alternative may need it ("" can be a real new_string)
        del result[key]
        dropped.append(key)
    notes = [f"ignored empty optional {', '.join(sorted(dropped))}"] if dropped else []
    # The same inside objects and lists of objects (files[].expected_hash);
    # an object whose schema declares no properties is data and stays whole.
    for key, item in list(result.items()):
        sub = properties.get(key)
        if not isinstance(sub, dict):
            continue
        if isinstance(item, dict):
            result[key], inner = drop_empty_optionals(sub, item)
            notes.extend(f"{key}: {note}" for note in inner)
        elif isinstance(item, list) and isinstance(sub.get("items"), dict):
            rows = []
            for index, row in enumerate(item):
                row, inner = drop_empty_optionals(sub["items"], row)
                rows.append(row)
                notes.extend(f"{key}[{index}]: {note}" for note in inner)
            result[key] = rows
    if not notes:
        return value, []
    return result, notes


def _parse_as(expected: str, text: str) -> Any:
    stripped = text.strip()
    if expected == "boolean":
        lowered = stripped.lower()
        return {"true": True, "false": False}.get(lowered, _NO_VALUE)
    if expected in ("integer", "number"):
        try:
            number = json.loads(stripped)
        except ValueError:
            return _NO_VALUE
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            return _NO_VALUE
        if expected == "integer" and isinstance(number, float):
            return int(number) if number.is_integer() else _NO_VALUE
        return number
    if expected in ("array", "object"):
        if not stripped.startswith("[" if expected == "array" else "{"):
            return _NO_VALUE
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return _NO_VALUE
        return parsed if _matches_type(expected, parsed) else _NO_VALUE
    return _NO_VALUE


def validate_against(schema: dict[str, Any], value: Any) -> list[str]:
    """Return a list of human-readable violations (empty list = valid)."""
    errors: list[str] = []
    _validate(schema, value, "$", errors)
    return errors


def _validate(schema: dict[str, Any], value: Any, path: str, errors: list[str]) -> None:
    if not isinstance(schema, dict):
        return
    for keyword in ("anyOf", "oneOf"):
        if keyword in schema:
            matches = sum(not validate_against(branch, value) for branch in schema[keyword])
            if matches == 0 or (keyword == "oneOf" and matches != 1):
                alternatives = _required_alternatives(schema[keyword])
                if alternatives is None:
                    errors.append(f"{path}: does not match {keyword}")
                else:
                    # Say what to send: "does not match oneOf" taught a
                    # model nothing it could correct.
                    errors.append(_alternatives_error(path, keyword, alternatives, matches, value))
                return
    for branch in schema.get("allOf", []):
        _validate(branch, value, path, errors)
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: value must be one of {schema['enum']}")
        return

    expected_type = schema.get("type")
    if expected_type is not None and not _matches_type(expected_type, value):
        example = _TYPE_EXAMPLES.get(expected_type) if isinstance(expected_type, str) else None
        hint = f" (send a JSON {expected_type}, e.g. {example})" if example else ""
        errors.append(f"{path}: expected type {expected_type}, got {type_name(value)}{hint}")
        return

    if isinstance(value, dict):
        props: dict[str, Any] = schema.get("properties", {})
        for key, sub in props.items():
            if key in value:
                _validate(sub, value[key], f"{path}.{key}", errors)
        for key in schema.get("required", ()):
            if key not in value:
                errors.append(
                    f"{path}: missing required property {key!r}{_expected(props.get(key))}"
                )
        additional = schema.get("additionalProperties", True)
        for key in value:
            if key in props:
                continue
            if additional is False:
                errors.append(f"{path}: unexpected property {key!r}")
            elif isinstance(additional, dict):
                _validate(additional, value[key], f"{path}.{key}", errors)

    # With the numbers (A7): «exceeds maxLength» did not say by how much.
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errors.append(f"{path}: has {len(value)} characters; minimum {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: has {len(value)} characters; maximum {schema['maxLength']}")
        if "pattern" in schema:
            try:
                if re.search(schema["pattern"], value) is None:
                    errors.append(f"{path}: does not match the pattern {schema['pattern']}")
            except re.error:
                errors.append(f"{path}: invalid schema pattern")

    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{path}: has {len(value)} items; minimum {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: has {len(value)} items; maximum {schema['maxItems']}")
        if schema.get("uniqueItems") and any(item in value[:i] for i, item in enumerate(value)):
            errors.append(f"{path}: array items must be unique")

    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            _validate(schema["items"], item, f"{path}[{index}]", errors)

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            errors.append(f"{path}: number must be finite")
            return
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: value {value} is below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: value {value} is above maximum {schema['maximum']}")


def _alternatives_error(
    path: str, keyword: str, alternatives: list[str], matches: int, value: Any
) -> str:
    """Which forms there are, what arrived and what each begun form still needs.

    «(got none)» alone, with half of a form sent, had a model repeat the same
    call three times and then rewrite the whole file (2026-12 review, A1).
    """
    which = "exactly one" if keyword == "oneOf" else "at least one"
    head = f"{path}: provide {which} of: {' | '.join(alternatives)}"
    if not isinstance(value, dict):
        return f"{head} (got {'more than one' if matches > 1 else 'none'})"
    forms = [alternative.split(" + ") for alternative in alternatives]
    complete = [" + ".join(form) for form in forms if all(key in value for key in form)]
    if len(complete) > 1:
        return f"{head} (got more than one: {' and '.join(complete)}); send only one"
    if not value:
        return f"{head} (got none)"
    begun = [
        (form, [key for key in form if key not in value])
        for form in forms
        if any(key in value for key in form)
    ]
    text = f"{head}; received {', '.join(sorted(value))}"
    if not begun:
        return text + ", which starts none of them"
    return (
        text
        + "; "
        + "; ".join(
            f"{' + '.join(form)} still needs {', '.join(missing)}" for form, missing in begun
        )
    )


def _matches_type(expected: str | list[str], value: Any) -> bool:
    if isinstance(expected, list):
        return any(_matches_type(item, value) for item in expected)
    python_type = _TYPE_NAMES.get(expected)
    if python_type is None:
        return True
    if expected in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, python_type)


def type_name(value: Any) -> str:
    if value is None:
        return "null"
    return type(value).__name__


def _expected(schema: Any) -> str:
    """What a missing property takes, so the model can fix the call in one go.

    `missing required property 'result'` alone left a model re-sending the
    same call; naming the allowed values is the correction it needs.
    """
    if not isinstance(schema, dict):
        return ""
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return " (one of: " + ", ".join(str(value) for value in enum) + ")"
    kind = schema.get("type")
    return f" ({kind})" if isinstance(kind, str) else ""


def declared_properties(schema: Any) -> set[str] | None:
    """Top-level argument names a schema declares, or None if it accepts any key.

    Properties declared only inside anyOf/oneOf/allOf branches count too. An
    explicit truthy ``additionalProperties`` (or a schema that declares no
    properties at all) means the tool takes free-form keys.
    """
    if not isinstance(schema, dict):
        return None
    additional = schema.get("additionalProperties")
    if additional is not None and additional is not False:
        return None
    names: set[str] = set()
    declares = False
    if isinstance(schema.get("properties"), dict):
        names.update(schema["properties"])
        declares = True
    for keyword in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(keyword, ()) or ():
            if not isinstance(branch, dict):
                continue
            branch_additional = branch.get("additionalProperties")
            if branch_additional is not None and branch_additional is not False:
                return None
            if isinstance(branch.get("properties"), dict):
                names.update(branch["properties"])
                declares = True
    return names if declares else None


def unknown_arguments_message(tool_name: str, schema: dict[str, Any], unknown: list[str]) -> str:
    """Name the unknown arguments, the closest accepted one and its meaning."""
    accepted = sorted(declared_properties(schema) or ())
    props: dict[str, Any] = {}
    for source in [schema, *(schema.get(k, ()) or () for k in ("anyOf", "oneOf", "allOf"))]:
        branches = source if isinstance(source, (list, tuple)) else [source]
        for branch in branches:
            if isinstance(branch, dict) and isinstance(branch.get("properties"), dict):
                props.update(branch["properties"])
    parts = []
    for name in unknown:
        hint = ""
        match = difflib.get_close_matches(name, accepted, n=1, cutoff=0.6)
        if match:
            described = props.get(match[0], {})
            description = described.get("description") if isinstance(described, dict) else None
            meaning = f": {description}" if description else ""
            hint = f" (did you mean {match[0]!r}{meaning})"
        parts.append(f"{name!r}{hint}")
    noun = "parameter" if len(unknown) == 1 else "parameters"
    takes = f"Accepted: {', '.join(accepted)}." if accepted else "It takes no parameters."
    return f"{tool_name} does not accept {noun} {', '.join(parts)}; nothing was run. {takes}"
