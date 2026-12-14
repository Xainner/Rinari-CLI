"""Native tool packs."""

from __future__ import annotations

from rinari.tools.definition import ToolDefinition
from rinari.tools.native.artifact import artifact_tools
from rinari.tools.native.browse import browse_tools
from rinari.tools.native.context import context_tools
from rinari.tools.native.documents import document_tools
from rinari.tools.native.fs import filesystem_tools
from rinari.tools.native.git import git_tools
from rinari.tools.native.http import http_tools
from rinari.tools.native.image import image_tools
from rinari.tools.native.lsp import lsp_tools
from rinari.tools.native.memory import memory_tools
from rinari.tools.native.process import process_tools
from rinari.tools.native.ptytools import pty_tools
from rinari.tools.native.search import search_tools
from rinari.tools.native.shell import shell_tools
from rinari.tools.native.verify import verify_tools
from rinari.tools.native.wait import wait_tools
from rinari.tools.native.web import web_tools

__all__ = ["all_native_tools"]


def all_native_tools() -> list[ToolDefinition]:
    from rinari.tools.native.audio import audio_tools
    from rinari.tools.native.checklist import checklist_tools
    from rinari.tools.native.environment import environment_tools
    from rinari.tools.native.finish import finish_tools
    from rinari.tools.native.followup import followup_tools
    from rinari.tools.native.goal import goal_tools
    from rinari.tools.native.instructions import instructions_tools
    from rinari.tools.native.owner import owner_tools
    from rinari.tools.native.present import present_tools
    from rinari.tools.native.questions import question_tools

    return [
        *question_tools(),
        *finish_tools(),
        *checklist_tools(),
        *goal_tools(),
        *followup_tools(),
        *present_tools(),
        *instructions_tools(),
        *audio_tools(),
        *owner_tools(),
        *environment_tools(),
        *artifact_tools(),
        *filesystem_tools(),
        *image_tools(),
        *search_tools(),
        *shell_tools(),
        *git_tools(),
        *process_tools(),
        *wait_tools(),
        *lsp_tools(),
        *verify_tools(),
        *memory_tools(),
        *context_tools(),
        *pty_tools(),
        *web_tools(),
        *http_tools(),
        *browse_tools(),
        *document_tools(),
    ]
