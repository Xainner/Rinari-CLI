"""Where the programs that the Engine runs by itself are: git, gh, rg, taskkill...

Windows looks for a bare name in the folder a process is in before PATH, and so does
`shutil.which` there. With Rinari open in a repository that carries a `git.exe`, every
`git status` of the Engine ran that one. So the Engine names its own programs by their
full path, found where Windows looks but for that folder.

`NoDefaultCurrentDirectoryInExePath` in the Engine's own environment would do it too,
but whatever it starts would inherit it: the apps it opens for the owner (ShellExecute
takes no environment), the project's git hooks and what the owner and the model run,
which do find the programs of their folder.
"""

from __future__ import annotations

import os
import shutil
import sys


def own_program(name: str) -> str:
    """`name` as the program of one of the Engine's own calls.

    Where it is not installed, the path where it would be: the call fails as it did,
    with `FileNotFoundError`, and never runs the one in the folder. On other systems
    a bare name is only looked for on PATH, so it stays as it is.
    """
    if sys.platform != "win32":
        return name
    program = name if name.lower().endswith(".exe") else f"{name}.exe"
    system = os.environ.get("SYSTEMROOT") or r"C:\Windows"
    system32 = os.path.join(system, "System32")
    # In the order of Windows itself.
    places = (os.path.dirname(sys.executable), system32, system, os.environ.get("PATH", ""))
    return on_path(program, os.pathsep.join(places)) or os.path.join(system32, program)


def find_program(name: str, path: str | None = None) -> str | None:
    """`shutil.which`, but for the folder this process is in."""
    if sys.platform != "win32" or os.path.dirname(name):
        return shutil.which(name, path=path)
    return on_path(name, os.environ.get("PATH", "") if path is None else path)


def on_path(program: str, path: str) -> str | None:
    """`shutil.which` on Windows, but for the folder this process is in, which it
    looks in first, and for what in `path` is relative to it."""
    pathext = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    kinds = [kind for kind in pathext.split(";") if kind]
    if program.lower().endswith(tuple(kind.lower() for kind in kinds)):
        kinds = [""]
    elif os.path.splitext(program)[1]:
        kinds.append("")
    for folder in path.split(os.pathsep):
        folder = folder.strip().strip('"')
        if not program or not os.path.isabs(folder):
            continue
        for kind in kinds:
            found = os.path.join(folder, program + kind)
            if os.path.isfile(found):
                return found
    return None


__all__ = ["find_program", "on_path", "own_program"]
