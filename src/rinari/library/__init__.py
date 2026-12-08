"""The owner's library: what follows them to every environment (plan «Entornos», E7b).

Skills, memory about the owner and what they forgot, project memory by repo,
souls, the global ``RINARI.md``, profiles, the definitions of providers and
remote connectors, and three preferences. See :mod:`rinari.library.sync`.
"""

from rinari.library.sync import HUB, LIBRARY_VERSION, LibraryError, LibrarySync

__all__ = ["HUB", "LIBRARY_VERSION", "LibraryError", "LibrarySync"]
