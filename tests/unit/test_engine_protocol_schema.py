import json
import re
from pathlib import Path


def test_protocol_schema_is_versioned_and_covers_stabilization_methods() -> None:
    path = Path(__file__).parents[2] / "src/rinari/engine_protocol/schema/v1.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    methods = set(schema["$defs"]["method"]["enum"])
    events = set(schema["$defs"]["event"]["enum"])
    assert schema["$id"].endswith("/v1.json")
    assert {"project.status", "session.fork", "model.discovery.start"} <= methods
    assert {"turn.stopped", "governor.progress", "model.discovery.completed"} <= events


def test_protocol_schema_matches_server_method_inventory() -> None:
    root = Path(__file__).parents[2]
    schema = json.loads(
        (root / "src/rinari/engine_protocol/schema/v1.json").read_text(encoding="utf-8")
    )
    source = (root / "src/rinari/engine_protocol/server.py").read_text(encoding="utf-8")
    # `\s*` para tolerar llamadas partidas en varias líneas por el formateador.
    registered = set(re.findall(r'_dispatcher\.register\(\s*"([^"]+)"', source))
    media_source = (root / "src/rinari/engine_protocol/media.py").read_text(encoding="utf-8")
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', media_source))
    documents_source = (root / "src/rinari/engine_protocol/documents.py").read_text(
        encoding="utf-8"
    )
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', documents_source))
    speech_source = (root / "src/rinari/engine_protocol/speech.py").read_text(encoding="utf-8")
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', speech_source))
    mcp_auth_source = (root / "src/rinari/engine_protocol/mcp_auth.py").read_text(encoding="utf-8")
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', mcp_auth_source))
    # Permissions per connector and per tool (connectors plan, C5).
    mcp_tools_source = (root / "src/rinari/engine_protocol/mcp_tools.py").read_text(
        encoding="utf-8"
    )
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', mcp_tools_source))
    connectors_source = (root / "src/rinari/engine_protocol/mcp_connectors.py").read_text(
        encoding="utf-8"
    )
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', connectors_source))
    advanced_source = (root / "src/rinari/engine_protocol/advanced.py").read_text(encoding="utf-8")
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', advanced_source))
    tree_source = (root / "src/rinari/engine_protocol/workspace_tree.py").read_text(
        encoding="utf-8"
    )
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', tree_source))
    usage_source = (root / "src/rinari/engine_protocol/usage_report.py").read_text(encoding="utf-8")
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', usage_source))
    review_source = (root / "src/rinari/engine_protocol/review_export.py").read_text(
        encoding="utf-8"
    )
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', review_source))
    library_source = (root / "src/rinari/engine_protocol/library.py").read_text(encoding="utf-8")
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', library_source))
    secret_source = (root / "src/rinari/engine_protocol/secret_copy.py").read_text(encoding="utf-8")
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', secret_source))
    voice_source = (root / "src/rinari/voice/service.py").read_text(encoding="utf-8")
    registered.update(re.findall(r'dispatcher\.register\(\s*"([^"]+)"', voice_source))
    assert set(schema["$defs"]["method"]["enum"]) == registered


def test_protocol_schema_is_codegen_ready_for_desktop_dtos() -> None:
    path = Path(__file__).parents[2] / "src/rinari/engine_protocol/schema/v1.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    generated = set(schema["x-codegen-definitions"])
    assert {
        "attachment",
        "sessionSummary",
        "projectSummary",
        "usageSnapshot",
        "governorSnapshot",
        "protocolError",
    } <= generated
    governor = schema["$defs"]["governorSnapshot"]
    assert {"compactions", "context_pressure", "progress"} <= set(governor["properties"])


def test_protocol_session_summary_covers_runtime_states() -> None:
    path = Path(__file__).parents[2] / "src/rinari/engine_protocol/schema/v1.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    states = set(schema["$defs"]["sessionSummary"]["properties"]["state"]["enum"])
    # The runtime stores interrupted/stopped on sessions (timeouts, cancels);
    # session.list returns them and desktop clients must keep them visible.
    assert {"active", "interrupted", "stopped", "closed", "archived"} <= states
