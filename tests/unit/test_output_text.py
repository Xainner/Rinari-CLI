"""What programs write, as text: each line in the encoding it was written in.

The code pages of Windows and the letters of the user's languages are given here, so
these run the same on every system. The last ones run Windows' own commands.
"""
# Text in other alphabets, on purpose.
# ruff: noqa: RUF001

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.shared import output_text
from rinari.shared.clock import FakeClock
from rinari.shared.output_text import OutputDecoder, decode_output, program_text
from rinari.shared.paths import ENV_HOME
from rinari.tools.definition import ToolContext
from rinari.tools.native import process as processes
from rinari.tools.native.shell import shell_exec

SPANISH = output_text._Letters(
    own=frozenset("áéíñóúü"), borrowed=frozenset("ªºàăâåäãāæçèĕêëēìĭîïīòŏôöøōœùŭûūÿ")
)


@pytest.fixture
def windows(monkeypatch):
    """A Windows with these code pages; by default, one in Spanish."""

    def use(console="cp850", system="cp1252", letters=SPANISH):
        pages = (console, system) if console != system else (console,)
        monkeypatch.setattr(output_text, "_pages", lambda: pages)
        monkeypatch.setattr(output_text, "_letters", lambda _pages: letters)

    use()
    return use


# ---------------------------------------------------------------------------
# One output, several programs
# ---------------------------------------------------------------------------


def test_each_line_is_read_in_the_encoding_of_its_program(windows) -> None:
    lines = [
        ("cp850", " El volumen de la unidad C no tiene etiqueta."),
        ("cp850", " El número de serie del volumen es: 0031-A96D"),
        ("utf-8", "✓ compilación lista en 3 s — 日本語"),
        ("ascii", "plain"),
        ("cp1252", "«Configuración» añadida… ¿continuar?"),
        ("cp1252", "Acción 2º: sesión iniciada – 100 €"),
        ("cp850", "│ Año │ Código │"),
    ]
    data = b"".join((text + "\r\n").encode(page) for page, text in lines)
    assert decode_output(data) == "".join(text + "\r\n" for _, text in lines)


@pytest.mark.parametrize(
    ("console", "system", "lines"),
    [
        ("cp850", "cp1252", ["O sistema não pôde encontrar o arquivo.", "Operação concluída."]),
        ("cp850", "cp1252", ["Le fichier spécifié est introuvable.", "Opération annulée à 10 h."]),
        ("cp850", "cp1252", ["Überprüfen Sie die Größe.", "Datei wurde gelöscht."]),
        ("cp852", "cp1250", ["Nie można odnaleźć pliku.", "Błąd składni w wierszu 3."]),
        ("cp852", "cp1250", ["Systém nemůže nalézt uvedený soubor.", "Příkaz byl dokončen."]),
        ("cp866", "cp1251", ["Не удается найти указанный файл.", "Команда выполнена."]),
        ("cp737", "cp1253", ["Δεν είναι δυνατή η εύρεση του αρχείου.", "Ολοκληρώθηκε."]),
        ("cp857", "cp1254", ["Belirtilen dosya bulunamadı.", "İşlem tamamlandı, değişiklik yok."]),
        ("cp932", "cp932", ["指定されたファイルが見つかりません。", "完了しました。"]),
        ("cp949", "cp949", ["지정된 파일을 찾을 수 없습니다.", "완료되었습니다."]),
        ("cp936", "cp936", ["系统找不到指定的文件。", "操作成功完成。"]),
    ],
    ids=["pt", "fr", "de", "pl", "cs", "ru", "el", "tr", "ja", "ko", "zh"],
)
def test_other_languages_and_their_pages(windows, console, system, lines) -> None:
    """Without the letters of the language: a Windows that cannot tell them."""
    windows(console, system, letters=None)
    text = "\r\n".join([*lines, ""])
    for page in {console, system}:
        assert decode_output(text.encode(page)) == text
    assert decode_output(text.encode("utf-8")) == text


def test_the_letters_of_the_user_tell_a_lone_word(windows) -> None:
    """In the console's page `á` is written with the byte that is `ß` in the system's."""
    assert decode_output("cuándo".encode("cp1252")) == "cuándo"
    windows(letters=None)
    assert decode_output("cuándo".encode("cp1252")) == "cußndo"


def test_what_a_line_leaves_open_its_neighbours_settle(windows) -> None:
    doubtful = "Quitar…\r\n".encode("cp1252")
    assert decode_output(doubtful) == "Quitarà\r\n"
    before, after = "¿Añadir la sesión?\r\n", "Configuración rápida\r\n"
    text = before.encode("cp1252") + doubtful + after.encode("cp1252")
    assert decode_output(text) == f"{before}Quitar…\r\n{after}"


def test_drawings_and_signs_of_the_console(windows) -> None:
    drawn = "┌─────┬──────┐\r\n│ Año │ Días │\r\n└─────┴──────┘\r\n███░░ 60 %\r\n25 °C ± 2\r\n"
    assert decode_output(drawn.encode("cp850")) == drawn


def test_the_colours_of_a_terminal_are_not_part_of_a_word(windows) -> None:
    for text in ("\x1b[31;1mÚltima línea\x1b[0m\r\n", "\x1b[32m¿Índice?\x1b[0m listo\r\n"):
        for page in ("cp850", "cp1252", "utf-8"):
            assert decode_output(text.encode(page)) == text


def test_only_windows_has_code_pages(monkeypatch) -> None:
    monkeypatch.setattr(output_text, "_pages", lambda: ())
    assert decode_output(b"a\xf1o") == "a\ufffdo"
    assert OutputDecoder().decode(b"a\xf1o") == "a\ufffdo"


# ---------------------------------------------------------------------------
# Pieces of a character
# ---------------------------------------------------------------------------


def test_half_a_character_waits_when_more_is_coming(windows) -> None:
    data = "año 日本".encode()
    assert decode_output(data[:-1], cut_end=True) == "año 日"
    assert decode_output("ñandú".encode()[1:], cut_start=True) == "andú"
    # Nothing more is coming: that byte is a letter of the console's page.
    assert decode_output("un café".encode("cp850")) == "un café"
    assert decode_output(b"un caf\xc3", cut_end=True) == "un caf"


def test_live_output_says_the_same_in_any_pieces(windows) -> None:
    lines = ["Configuración añadida", "¿Qué pasó?", "plain", "Última sesión: ayer", "Año 2º"]
    choose = random.Random(7)
    for page in ("cp850", "cp1252", "utf-8"):
        data = "\r\n".join(lines * 6).encode(page)
        for size in (1, 2, 3, 40, len(data)):
            live, shown, at = OutputDecoder(), [], 0
            while at < len(data):
                step = choose.randint(1, size)
                shown.append(live.decode(data[at : at + step]))
                at += step
            shown.append(live.decode(b"", final=True))
            assert "".join(shown) == data.decode(page), (page, size)


def test_live_output_does_not_hold_a_line_until_it_ends(windows) -> None:
    live = OutputDecoder()
    assert live.decode("¿Añadir el archivo? [s/n] ".encode("cp850")) == "¿Añadir el archivo? [s/n] "
    assert live.decode("sí\r\n".encode("cp850")) == "sí\r\n"


# ---------------------------------------------------------------------------
# UTF-16, lists with zeros, and what is not text
# ---------------------------------------------------------------------------


def test_utf16_among_the_lines_of_other_programs(windows) -> None:
    listed = "Distribuciones de subsistema:\r\nUbuntu (predeterminado)\r\n名前 Linux\r\n"
    wide = listed.encode("utf-16-le")
    assert decode_output(wide) == listed
    assert decode_output(b"\xff\xfe" + "año".encode("utf-16-le")) == "año"
    for before in ("listo\r\n", "lista \r\n", "año\n"):
        text = before.encode("cp850") + wide + "después\r\n".encode("cp850")
        assert decode_output(text) == f"{before}{listed}después\r\n"
    live = OutputDecoder()
    assert live.decode(wide[:9]) + live.decode(wide[9:]) + live.decode(b"", final=True) == listed


@pytest.mark.parametrize(
    "items",
    [["a.txt"], ["a.txt", "b.txt"], ["a", "b"], ["src/año.py", "x"], ["one\n\n", "two\nmore\n"]],
)
def test_a_list_separated_by_zeros_is_not_utf16(windows, items) -> None:
    """`git ls-files -z`, `git log -z --format=%B`."""
    text = "".join(item + "\0" for item in items)
    assert decode_output(text.encode()) == text


def test_what_is_not_text_is_not_read_letter_by_letter(windows) -> None:
    data = bytes(range(256)) * 40
    assert decode_output(data) == data.decode("utf-8", "replace")


def test_a_letter_far_into_a_very_long_line(windows) -> None:
    text = '{"plain": 1}, ' * 20_000 + '"añadió la configuración"' + ', "plain"' * 20_000
    for page in ("cp850", "cp1252"):
        assert decode_output(text.encode(page)) == text


def test_program_text_ends_every_line_the_same_way(windows) -> None:
    assert program_text("uno\r\naño\rdos\n".encode("cp850")) == "uno\naño\ndos\n"
    assert program_text(None) == ""


# ---------------------------------------------------------------------------
# Every place that runs a program
# ---------------------------------------------------------------------------

SAID, WARNED = "configuración añadida", "aviso: la sesión caducó"


@pytest.fixture
def program(tmp_path, windows):
    """Writes as an old Windows program does, on its output and on its errors."""
    script = tmp_path / "old_program.py"
    script.write_text(
        "import sys\n"
        f"sys.stdout.buffer.write({(SAID + chr(10)).encode('cp850')!r})\n"
        f"sys.stderr.buffer.write({(WARNED + chr(10)).encode('cp850')!r})\n"
        "raise SystemExit(int(sys.argv[1]))\n",
        encoding="utf-8",
    )
    return lambda code=0: [sys.executable, str(script), str(code)]


def context(tmp_path, sink=None, max_bytes=65536):
    return ToolContext(
        session_id="ses_output",
        kind="PROJECT",
        cwd=tmp_path,
        project_root=tmp_path,
        user_home=tmp_path,
        profile="workspace",
        sandbox=FilesystemSandbox(read_root=tmp_path, write_roots=(tmp_path,)),
        limits=ProcessLimits(timeout_s=30, max_output_bytes=max_bytes),
        artifact_root=tmp_path / "artifacts",
        clock=FakeClock(),
        output_sink=sink,
        processes=processes.ProcessRegistry(),
    )


def test_a_command_in_its_result_and_live(tmp_path, program) -> None:
    live = {"stdout": "", "stderr": ""}

    def sink(stream, text):
        live[stream] += text

    result = shell_exec({"argv": program()}, context(tmp_path, sink))
    assert (result.data["stdout"].strip(), result.data["stderr"].strip()) == (SAID, WARNED)
    assert live == {"stdout": result.data["stdout"], "stderr": result.data["stderr"]}


def test_the_whole_output_of_a_command_that_is_cut(tmp_path, program) -> None:
    result = shell_exec({"argv": program()}, context(tmp_path, max_bytes=9))
    assert result.data["truncated"] is True
    assert result.data["stdout"] == SAID[:9]
    assert result.captured_output["stdout"].strip() == SAID


def test_a_process_in_the_background(tmp_path, program) -> None:
    from rinari.tools.native.wait import wait_for

    ctx = context(tmp_path)
    handle = processes.process_start({"argv": program()}, ctx).data["handle"]
    waited = wait_for({"handle": handle, "output": SAID, "timeout_s": 15}, ctx)
    assert waited.data["ready"] is True, waited
    assert processes.process_wait({"handle": handle, "timeout_s": 15}, ctx).data["exit_code"] == 0
    said = processes.process_output({"handle": handle}, ctx).data
    assert (said["stdout"].strip(), said["stderr"].strip()) == (SAID, WARNED)
    lines = processes.process_logs({"handle": handle, "grep": "sesión"}, ctx).data["lines"]
    assert lines == [WARNED]


def test_a_scheduled_command(tmp_path, program) -> None:
    from rinari.engine_protocol.schedule import run_scheduled_command

    spec = {"command": subprocess.list2cmdline(program())}
    output = run_scheduled_command(spec, str(tmp_path))["output"]
    assert SAID in output and WARNED in output


def test_a_shell_hook(program) -> None:
    from rinari.hooks.engine import _run_shell

    assert _run_shell(subprocess.list2cmdline(program()), {"event": "x"}, 30) == SAID + "\n"
    with pytest.raises(RuntimeError, match=f"exit 3: {WARNED}"):
        _run_shell(subprocess.list2cmdline(program(3)), {"event": "x"}, 30)


@pytest.mark.parametrize("command", [["verify"], ["sandbox", "exec", "--yes", "--"]])
def test_the_commands_of_the_terminal(tmp_path, monkeypatch, program, command) -> None:
    from rinari.cli.main import app

    monkeypatch.setenv(ENV_HOME, str(tmp_path / "rinari-home"))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["--json", *command, *program()], catch_exceptions=False)
    data = json.loads(result.output)["data"]
    assert (data["stdout"].strip(), data["stderr"].strip()) == (SAID, WARNED)


def test_a_diff_of_a_file_that_is_not_utf8_and_a_list_of_names(tmp_path, windows) -> None:
    from rinari.projects._git_process import run_git

    def git(*args):
        who = ["-c", "user.name=t", "-c", "user.email=t@t"]
        result = run_git(tmp_path, [*who, *args], timeout_s=30)
        assert result.returncode == 0, result
        return result.stdout

    git("init", "-q")
    (tmp_path / "a.txt").write_bytes("año\n".encode("cp1252"))
    git("add", ".")
    git("commit", "-qm", "init")
    (tmp_path / "a.txt").write_bytes("año\nconfiguración\n".encode("cp1252"))
    assert "+configuración\n" in git("diff", "--no-color")
    assert git("diff", "--name-only", "-z") == "a.txt\0"


def test_who_has_a_port_in_a_windows_in_another_language(monkeypatch, windows) -> None:
    said = {
        "netstat": "  Proto  Lokale Adresse  Remoteadresse  Status  PID\r\n"
        "  TCP    127.0.0.1:5173  127.0.0.1:61000  HERGESTELLT  11\r\n"
        "  TCP    127.0.0.1:5173  0.0.0.0:0        ABHÖREN      42\r\n",
        "tasklist": '"größe.exe","42","Console","1","9.999 K"\r\n',
    }

    def run(argv, **_kwargs):
        text = said[os.path.basename(argv[0]).removesuffix(".exe")]
        return subprocess.CompletedProcess(argv, 0, text.encode("cp850"), b"")

    monkeypatch.setattr(processes.sys, "platform", "win32")
    monkeypatch.setattr(processes.subprocess, "run", run)
    assert processes._port_owner(5173) == "pid 42 (größe.exe)"


# ---------------------------------------------------------------------------
# Windows itself
# ---------------------------------------------------------------------------

PYTHON_LIST = "import os; print(*sorted(os.listdir()), sep='\\n')"


def in_every_page(name: str) -> bool:
    """Whether this Windows can write it: the console of one in English has no `Ú`."""
    try:
        return all(name.encode(page) for page in output_text._pages())
    except UnicodeEncodeError:
        return False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' own programs")
@pytest.mark.parametrize(
    "arguments",
    [
        {"command": "dir"},
        {"command": "dir /b & echo Configuración"},
        {"argv": ["powershell", "-NoProfile", "-NonInteractive", "-Command", "ls -Name"]},
        {"argv": ["pwsh", "-NoProfile", "-NonInteractive", "-Command", "ls -Name"]},
        {"argv": [sys.executable, "-X", "utf8=0", "-c", PYTHON_LIST]},
        {"argv": [sys.executable, "-X", "utf8=1", "-c", PYTHON_LIST]},
    ],
    ids=["cmd", "cmd-bare", "powershell", "pwsh", "python-system-page", "python-utf8"],
)
def test_a_folder_listed_by_the_programs_of_windows(tmp_path, monkeypatch, arguments) -> None:
    if "argv" in arguments and not shutil.which(arguments["argv"][0]):
        pytest.skip(f"no {arguments['argv'][0]} here")
    names = ["Configuración del año.txt", "¿Cuándo empezó.txt", "Última sesión.txt"]
    names = [name for name in names if in_every_page(name)]
    if not names:
        pytest.skip("this Windows writes none of these letters")
    folder = tmp_path / "carpeta"
    folder.mkdir()
    for name in names:
        (folder / name).write_text("x", encoding="utf-8")
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    live = []
    ctx = context(tmp_path, lambda _stream, text: live.append(text))
    said = shell_exec({**arguments, "cwd": str(folder)}, ctx).data["stdout"]
    assert [name for name in names if name in said] == names, said
    assert "".join(live) == said


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' own ICU")
def test_windows_tells_the_letters_of_a_language() -> None:
    letters = output_text._alphabet(["es-CR"], ("cp850", "cp1252"))
    assert set("áéíñóú") <= letters.own
    assert "ß" not in letters.own | letters.borrowed
    assert "ß" in output_text._alphabet(["es-CR", "de-DE"], ("cp850", "cp1252")).own
    assert output_text._alphabet(["not a language"], ("cp850", "cp1252")) is not None
    assert output_text._languages()
    assert os.linesep == "\r\n"
