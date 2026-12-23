"""Every tool the Engine can register, built on empty hosts (plan 0.4.6, P2b).

The inspection catalog leaves out what exists only in a session, with an option
on or on one system; contracts must hold for those too.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace

from rinari.agency.tools import direct_tools, presence_tools, team_tools
from rinari.mcp.resources import resource_tools
from rinari.tools.catalog import builtin_catalog
from rinari.tools.door import door_tool
from rinari.tools.native.artifact_import import artifact_import_tools
from rinari.tools.native.autonomy import autonomy_tools
from rinari.tools.native.channel import NATIVE, channel_tools
from rinari.tools.native.chat_hands import chat_hand_tools
from rinari.tools.native.children import child_tools
from rinari.tools.native.desktop import desktop_tools
from rinari.tools.native.image_create import image_create_tools
from rinari.tools.native.job_watch import job_watch_tools
from rinari.tools.native.messages import message_tools
from rinari.tools.registry import ToolRegistry


class _Host:
    def __getattr__(self, name):
        return None


def every_tool() -> ToolRegistry:
    registry = builtin_catalog()
    layout = SimpleNamespace(root=Path(tempfile.mkdtemp()))
    store = SimpleNamespace(_ctx=SimpleNamespace(layout=layout))
    host = _Host()
    extra = [
        *job_watch_tools(host),
        *image_create_tools(host),
        *child_tools(host),
        *chat_hand_tools(host),
        *autonomy_tools(host),
        *message_tools(host),
        *desktop_tools(host),
        *team_tools(host),
        *direct_tools(host),
        *presence_tools(host),
        *channel_tools(host, NATIVE),
        *channel_tools(host),
        *artifact_import_tools(store),
        *resource_tools(),
        door_tool(),
    ]
    for tool in extra:
        if registry.get(tool.name) is None:
            registry.register(tool)
    return registry


EVERY = every_tool()


def test_every_registered_tool_is_walked():
    assert len(EVERY.names()) >= 208
