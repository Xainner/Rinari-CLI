"""How well one search finds what a request needs (plan 0.4.6, one search).

A labelled set, made up for this test: requests in English and the same ones in
Spanish and in German, each with what answers it among the native tools, the
built-in skills, a connector with 120 operations and two small ones. Every other
request (`TASKS[::2]`) was used to tune the score; the rest only measure it.
The floors at the end are what the search reaches: a change that lowers one has
to say why. Deterministic, no model and no network.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

from rinari import skills as skills_package
from rinari.capability_search import capability_search_tool
from rinari.mcp.adapter import mcp_tool_definitions
from rinari.mcp.client import McpToolInfo
from rinari.mcp.permissions import stored_permissions, with_tool_setting
from rinari.policy.engine import PermissionProfile
from rinari.policy.network import NetworkGuard, NetworkPolicy
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.shared.clock import FakeClock
from rinari.skills.manifest import load_skill_manifest
from rinari.tools.catalog import builtin_catalog
from rinari.tools.definition import ToolContext
from rinari.tools.exposure import ToolExposure
from rinari.tools.registry import ToolRegistry

OFFICE, CHAT, NOTES = "Back Office", "Team Chat", "Notebook"
LANGUAGES = ("en", "es", "de")

# What each request needs: tool names, `skill:<name>`, and `office:`, `chat:` or
# `notes:` for the operations of the three connectors. More than one: any will do.
TASKS = [
    # -- native tools
    (
        "read a text aloud as a voice note",
        "leer un texto en voz alta como nota de voz",
        "einen Text als Sprachnachricht vorlesen",
        "audio.speak",
    ),
    (
        "transcribe a voice recording",
        "transcribir una grabación de voz",
        "eine Sprachaufnahme transkribieren",
        "audio.transcribe",
    ),
    (
        "open a website in the browser",
        "abrir un sitio web en el navegador",
        "eine Webseite im Browser öffnen",
        "browser.open browser.navigate",
    ),
    (
        "browser screenshot",
        "captura de pantalla del navegador",
        "Screenshot vom Browser",
        "browser.screenshot",
    ),
    (
        "fill in a form field on a web page",
        "rellenar un campo de un formulario en una página web",
        "ein Formularfeld auf einer Webseite ausfüllen",
        "browser.fill browser.type",
    ),
    (
        "search the web for recent news",
        "buscar noticias recientes en internet",
        "im Internet nach aktuellen Nachrichten suchen",
        "web.search",
    ),
    (
        "download a file from a url",
        "descargar un archivo de una url",
        "eine Datei von einer URL herunterladen",
        "web.download",
    ),
    (
        "schedule a daily reminder",
        "programar un recordatorio diario",
        "eine tägliche Erinnerung einplanen",
        "schedule.propose",
    ),
    (
        "cancel a scheduled task",
        "cancelar una tarea programada",
        "eine geplante Aufgabe abbrechen",
        "schedule.cancel",
    ),
    (
        "list my scheduled tasks",
        "ver mis tareas programadas",
        "meine geplanten Aufgaben anzeigen",
        "schedule.list",
    ),
    (
        "redact names in a pdf",
        "tachar nombres en un pdf",
        "Namen in einem PDF schwärzen",
        "pdf.redact skill:rinari-pdf",
    ),
    (
        "run sql over a large csv file",
        "consultar con sql un archivo csv grande",
        "eine große CSV-Datei mit SQL abfragen",
        "spreadsheets.query skill:rinari-spreadsheets",
    ),
    (
        "send a file to the owner on telegram",
        "enviar un archivo al dueño por telegram",
        "dem Besitzer eine Datei über Telegram schicken",
        "owner.deliver",
    ),
    (
        "remember a preference of the user",
        "recordar una preferencia del usuario",
        "sich eine Vorliebe des Nutzers merken",
        "memory.remember memory.propose",
    ),
    (
        "forget a stored memory",
        "olvidar un recuerdo guardado",
        "eine gespeicherte Erinnerung vergessen",
        "memory.forget",
    ),
    (
        "find references to a symbol in the code",
        "encontrar las referencias a un símbolo en el código",
        "Referenzen auf ein Symbol im Code finden",
        "search.references",
    ),
    (
        "run a script on a remote server over ssh",
        "ejecutar un script en un servidor remoto por ssh",
        "ein Skript per SSH auf einem entfernten Server ausführen",
        "ssh.run",
    ),
    (
        "gpu and memory of a remote machine",
        "gpu y memoria de una máquina remota",
        "GPU und Speicher eines entfernten Rechners",
        "ssh.inspect",
    ),
    ("recent commits", "commits recientes", "letzte Commits", "git.log"),
    (
        "show the git branches",
        "mostrar las ramas de git",
        "die Git-Branches anzeigen",
        "git.branch",
    ),
    (
        "see the last log lines of a running process",
        "ver las últimas líneas del registro de un proceso en marcha",
        "die letzten Logzeilen eines laufenden Prozesses sehen",
        "process.logs process.output",
    ),
    (
        "stop a running subagent",
        "detener un subagente en marcha",
        "einen laufenden Subagenten stoppen",
        "agent.cancel",
    ),
    (
        "compare two text files",
        "comparar dos archivos de texto",
        "zwei Textdateien vergleichen",
        "fs.diff",
    ),
    (
        "search my past conversations",
        "buscar en mis conversaciones pasadas",
        "meine früheren Unterhaltungen durchsuchen",
        "rinari.sessions",
    ),
    (
        "what happened yesterday across the chats",
        "qué pasó ayer en los chats",
        "was gestern in den Chats passiert ist",
        "rinari.diary",
    ),
    (
        "get all links of a web page",
        "sacar todos los enlaces de una página web",
        "alle Links einer Webseite holen",
        "web.links",
    ),
    (
        "unpack a zip attachment into a folder",
        "descomprimir un adjunto zip en una carpeta",
        "einen ZIP-Anhang in einen Ordner entpacken",
        "artifact.export",
    ),
    (
        "recalculate the formulas of a workbook",
        "recalcular las fórmulas de un libro",
        "die Formeln einer Arbeitsmappe neu berechnen",
        "spreadsheets.recalculate skill:rinari-spreadsheets",
    ),
    (
        "make a post request to an api",
        "hacer una petición post a una api",
        "eine POST-Anfrage an eine API senden",
        "http.request",
    ),
    (
        "wait until a port answers",
        "esperar a que un puerto responda",
        "warten bis ein Port antwortet",
        "wait.for",
    ),
    (
        "run a shell command",
        "ejecutar un comando de shell",
        "einen Shell-Befehl ausführen",
        "shell.exec",
    ),
    (
        "list the files of a folder",
        "listar los archivos de una carpeta",
        "die Dateien eines Ordners auflisten",
        "fs.list fs.glob",
    ),
    # No language server and no pseudo-terminal here: something else does it.
    (
        "jump to the definition of a function",
        "ir a la definición de una función",
        "zur Definition einer Funktion springen",
        "search.symbols",
    ),
    (
        "start an interactive terminal program",
        "iniciar un programa interactivo de terminal",
        "ein interaktives Terminalprogramm starten",
        "process.start shell.exec",
    ),
    # -- built-in skills
    (
        "make a powerpoint presentation about sales",
        "hacer una presentación de powerpoint sobre ventas",
        "eine PowerPoint-Präsentation über Verkäufe erstellen",
        "skill:rinari-presentations",
    ),
    (
        "write a word report with a table of contents",
        "escribir un informe de word con tabla de contenido",
        "einen Word-Bericht mit Inhaltsverzeichnis schreiben",
        "skill:rinari-documents",
    ),
    (
        "build an excel workbook with a budget",
        "crear un libro de excel con un presupuesto",
        "eine Excel-Arbeitsmappe mit einem Budget erstellen",
        "skill:rinari-spreadsheets",
    ),
    (
        "fill out a pdf form",
        "rellenar un formulario pdf",
        "ein PDF-Formular ausfüllen",
        "skill:rinari-pdf",
    ),
    (
        "review my code changes for bugs",
        "revisar mis cambios de código en busca de errores",
        "meine Codeänderungen auf Fehler prüfen",
        "skill:code-review",
    ),
    (
        "the ci pipeline is failing",
        "el pipeline de ci está fallando",
        "die CI-Pipeline schlägt fehl",
        "skill:fix-ci",
    ),
    (
        "refactor a module without changing its behavior",
        "refactorizar un módulo sin cambiar su comportamiento",
        "ein Modul refaktorieren ohne sein Verhalten zu ändern",
        "skill:refactor",
    ),
    (
        "write unit tests for a function",
        "escribir pruebas unitarias para una función",
        "Unit-Tests für eine Funktion schreiben",
        "skill:test",
    ),
    (
        "fix a bug and add a regression test",
        "corregir un error y agregar una prueba de regresión",
        "einen Bug beheben und einen Regressionstest hinzufügen",
        "skill:fix-bug",
    ),
    (
        "get oriented in an unfamiliar repository",
        "orientarme en un repositorio desconocido",
        "sich in einem unbekannten Repository zurechtfinden",
        "skill:repository-explore",
    ),
    (
        "research a topic with cited sources",
        "investigar un tema con fuentes citadas",
        "ein Thema mit zitierten Quellen recherchieren",
        "skill:research",
    ),
    (
        "save this procedure as a skill",
        "guardar este procedimiento como skill",
        "dieses Vorgehen als Skill speichern",
        "skill:skill-author skills.propose",
    ),
    (
        "why did rinari stop answering in this session",
        "por qué rinari dejó de responder en esta sesión",
        "warum hat Rinari in dieser Sitzung aufgehört zu antworten",
        "skill:rinari-handbook",
    ),
    (
        "implement a new feature with tests",
        "implementar una función nueva con pruebas",
        "eine neue Funktion mit Tests implementieren",
        "skill:implement-feature",
    ),
    (
        "review the generated slide deck",
        "revisar la presentación generada",
        "die erzeugte Präsentation prüfen",
        "skill:rinari-artifact-review",
    ),
    (
        "diagnose a crash that happens at random",
        "diagnosticar un fallo que ocurre al azar",
        "einen zufälligen Absturz diagnostizieren",
        "skill:debug",
    ),
    # -- the large connector, not named
    (
        "create an invoice for a customer",
        "crear una factura para un cliente",
        "eine Rechnung für einen Kunden erstellen",
        "office:create_invoice",
    ),
    (
        "refund a payment",
        "reembolsar un pago",
        "eine Zahlung erstatten",
        "office:refund_payment",
    ),
    (
        "track a shipment",
        "rastrear un envío",
        "eine Sendung verfolgen",
        "office:track_shipment",
    ),
    (
        "how many units of a product are left in stock",
        "cuántas unidades de un producto quedan en inventario",
        "wie viele Einheiten eines Produkts auf Lager sind",
        "office:get_stock_level",
    ),
    (
        "approve an employee expense",
        "aprobar un gasto de un empleado",
        "eine Mitarbeiterausgabe genehmigen",
        "office:approve_expense",
    ),
    (
        "close a support ticket",
        "cerrar un ticket de soporte",
        "ein Support-Ticket schließen",
        "office:close_ticket",
    ),
    (
        "list the suppliers",
        "listar los proveedores",
        "die Lieferanten auflisten",
        "office:list_suppliers",
    ),
    (
        "update the price of a product",
        "actualizar el precio de un producto",
        "den Preis eines Produkts aktualisieren",
        "office:update_product",
    ),
    (
        "sales summary by month",
        "resumen de ventas por mes",
        "Verkaufsübersicht nach Monat",
        "office:get_sales_summary",
    ),
    (
        "cancel a customer's subscription",
        "cancelar la suscripción de un cliente",
        "das Abonnement eines Kunden kündigen",
        "office:cancel_subscription",
    ),
    # -- the large connector, named
    (
        "back office send invoice by email",
        "back office enviar factura por correo",
        "Back Office Rechnung per E-Mail senden",
        "office:send_invoice",
    ),
    (
        "Back Office list orders",
        "Back Office listar pedidos",
        "Back Office Bestellungen auflisten",
        "office:list_orders",
    ),
    (
        "get a customer in Back Office",
        "ver un cliente en Back Office",
        "einen Kunden in Back Office ansehen",
        "office:get_customer",
    ),
    (
        "search back office contracts",
        "buscar contratos en back office",
        "Verträge in Back Office suchen",
        "office:list_contracts office:get_contract",
    ),
    # -- the small ones
    (
        "send a message to a channel",
        "enviar un mensaje a un canal",
        "eine Nachricht in einen Kanal senden",
        "chat:send_message",
    ),
    (
        "search messages in Team Chat",
        "buscar mensajes en Team Chat",
        "Nachrichten in Team Chat suchen",
        "chat:search_messages",
    ),
    (
        "create a note in the notebook",
        "crear una nota en el notebook",
        "eine Notiz im Notebook anlegen",
        "notes:create_note",
    ),
    ("rename a note", "renombrar una nota", "eine Notiz umbenennen", "notes:rename_note"),
    (
        "react to a message with an emoji",
        "reaccionar a un mensaje con un emoji",
        "auf eine Nachricht mit einem Emoji reagieren",
        "chat:add_reaction",
    ),
    (
        "append text to an existing note",
        "agregar texto a una nota existente",
        "Text an eine vorhandene Notiz anhängen",
        "notes:append_to_note",
    ),
]

# What each of these asks for exists and cannot run in this conversation: it has
# to be shown with what stops it, and never suggested.
STOPPED = [
    ("delete a customer", "office:delete_customer"),
    ("click a button in an app on my pc", "skill:computer-use"),
    ("hover information of a symbol", "lsp.hover"),
    ("run a tool directly on another computer of the owner", "environment.use"),
]

# The large connector: what each thing is called, what creating one says, what one
# of them has and the fields it takes.
_OBJECTS = {
    "invoice": (
        "Create an invoice for a customer, with its lines and due date.",
        "with its lines, taxes and payments",
        "customer_id lines due_date currency notes",
    ),
    "payment": (
        "Register a payment received from a customer.",
        "with its method and the invoice it settles",
        "invoice_id amount currency method paid_at",
    ),
    "quote": (
        "Draft a quote with prices that a customer can accept.",
        "with its lines and until when it holds",
        "customer_id lines valid_until notes",
    ),
    "customer": (
        "Add a customer with their contact details.",
        "with their addresses and balance",
        "name email phone tax_id address",
    ),
    "supplier": (
        "Add a supplier the company buys from.",
        "with their terms and contact person",
        "name email phone tax_id payment_terms",
    ),
    "product": (
        "Add a product to the catalogue, with its price and tax rate.",
        "with its price, tax rate and variants",
        "name sku price tax_rate_id description",
    ),
    "warehouse": (
        "Add a warehouse where stock is kept.",
        "with its address and manager",
        "name address manager_id",
    ),
    "order": (
        "Place an order for a customer.",
        "with its lines, status and shipping address",
        "customer_id lines shipping_address coupon_code",
    ),
    "shipment": (
        "Prepare the shipment of an order with a carrier.",
        "with its packages and carrier",
        "order_id carrier packages service",
    ),
    "coupon": (
        "Create a discount coupon with a code.",
        "with its discount, limits and uses",
        "code percent_off amount_off expires_at",
    ),
    "subscription": (
        "Start a subscription of a customer to a plan.",
        "with its plan and next renewal",
        "customer_id plan_id starts_at trial_days",
    ),
    "ticket": (
        "Open a support ticket for a customer.",
        "with its messages and priority",
        "customer_id subject body priority",
    ),
    "employee": (
        "Add an employee with their position and start date.",
        "with their position and manager",
        "name email position starts_at manager_id",
    ),
    "expense": (
        "File an expense of an employee with its receipt.",
        "with its receipt and who approved it",
        "employee_id amount currency category receipt_url",
    ),
    "contract": (
        "Create a contract with a customer or a supplier.",
        "with its parties, clauses and dates",
        "party_id title starts_at ends_at",
    ),
    "project": (
        "Create a project with a budget and a deadline.",
        "with its team, budget and progress",
        "name customer_id budget deadline",
    ),
    "meeting": (
        "Set up a meeting with its attendees.",
        "with its attendees and minutes",
        "title starts_at duration attendees",
    ),
    "webhook": (
        "Register a webhook that is called when something changes.",
        "with its url and the events it listens to",
        "url events secret",
    ),
    "tax_rate": (
        "Add a tax rate for a country or region.",
        "with its percentage and region",
        "name percentage country region",
    ),
    "report": (
        "Save the definition of a report.",
        "with its columns and filters",
        "name source columns filters",
    ),
}
_OPERATIONS = {
    "send_invoice": ("Email an invoice to its customer as a PDF.", "id to message"),
    "void_invoice": ("Void an issued invoice; its number is kept.", "id reason"),
    "mark_invoice_paid": ("Mark an invoice as paid by hand.", "id paid_at"),
    "refund_payment": ("Give back all or part of a payment.", "id amount reason"),
    "merge_customers": ("Merge two duplicate customers into one.", "keep_id merge_id"),
    "export_customers": ("Export the customers to a CSV file.", "columns"),
    "adjust_stock": (
        "Change how many units of a product a warehouse has.",
        "product_id warehouse_id units reason",
    ),
    "get_stock_level": (
        "How many units of a product are left in each warehouse.",
        "product_id",
    ),
    "track_shipment": ("Where a shipment is now, from its carrier.", "id"),
    "cancel_order": ("Cancel an order that has not shipped.", "id reason"),
    "cancel_subscription": ("Stop a subscription at the end of its period.", "id at_once"),
    "pause_subscription": ("Pause a subscription until a date.", "id until"),
    "assign_ticket": ("Give a support ticket to an employee.", "id employee_id"),
    "close_ticket": ("Close a support ticket with its resolution.", "id resolution"),
    "add_ticket_comment": ("Write a comment on a support ticket.", "id body internal"),
    "approve_expense": ("Approve an expense that an employee filed.", "id"),
    "reject_expense": ("Reject an expense, saying why.", "id reason"),
    "run_report": ("Run a saved report and return its rows.", "id date_from date_to"),
    "get_sales_summary": (
        "Sales by day, week or month, against the period before.",
        "date_from date_to group_by",
    ),
    "get_company_profile": ("The company's name, address and fiscal data.", ""),
}
_CHAT_TOOLS = {
    "send_message": ("Send a message to a channel or a person.", "channel text thread_id"),
    "list_channels": ("List the channels you can write in.", "limit"),
    "search_messages": ("Search messages by text, author or date.", "query channel limit"),
    "get_thread": ("Read a thread with its replies.", "channel thread_id"),
    "add_reaction": ("React to a message with an emoji.", "channel message_id emoji"),
    "upload_file": ("Upload a file to a channel.", "channel path title"),
}
_NOTES_TOOLS = {
    "search_notes": ("Search the notes by their text or tags.", "query limit"),
    "read_note": ("Read one note in full.", "path"),
    "create_note": ("Create a note in a folder.", "path content"),
    "append_to_note": ("Add text at the end of a note.", "path content"),
    "rename_note": ("Rename or move a note.", "path new_path"),
    "delete_note": ("Delete a note.", "path"),
    "list_folders": ("List the folders of the notebook.", ""),
}


def _operation(name: str, description: str, fields: str) -> McpToolInfo:
    names = fields.split()
    properties = {
        field: {"type": "string", "description": f"The {field.replace('_', ' ')}."}
        for field in names
    }
    verb = name.split("_", 1)[0]
    return McpToolInfo(
        name=name,
        description=description,
        input_schema={"type": "object", "properties": properties, "required": names[:1]},
        annotations={
            "readOnlyHint": verb in ("list", "get", "search", "read", "track"),
            "destructiveHint": verb == "delete",
        },
    )


def office_operations() -> list[McpToolInfo]:
    found = []
    for thing, (creating, has, fields) in _OBJECTS.items():
        words = thing.replace("_", " ")
        found += [
            _operation(
                f"list_{thing}s",
                f"List the {words}s, newest first, with filters by status and date.",
                "status created_after created_before page page_size",
            ),
            _operation(f"get_{thing}", f"Get one {words} by its id, {has}.", "id"),
            _operation(f"create_{thing}", creating, fields),
            _operation(f"update_{thing}", f"Change the fields of one {words}.", f"id {fields}"),
            _operation(f"delete_{thing}", f"Delete one {words} for good.", "id"),
        ]
    return found + [_operation(name, *what) for name, what in _OPERATIONS.items()]


def _connector(server: str, tools: dict[str, tuple[str, str]]) -> list:
    return mcp_tool_definitions(server, [_operation(name, *what) for name, what in tools.items()])


def full_name(name: str) -> str:
    """The registered name of what a request needs (`office:get_order`)."""
    where, colon, rest = name.partition(":")
    servers = {"office": OFFICE, "chat": CHAT, "notes": NOTES}
    if colon and where in servers:
        return f"mcp.{servers[where].replace(' ', '_')}.{rest}"
    return name


def world_registry() -> ToolRegistry:
    """Every native tool and the three connectors, one operation of them blocked."""
    registry = builtin_catalog()
    blocked = with_tool_setting(stored_permissions(None), "delete_customer", decision="deny")
    registry.register_all(mcp_tool_definitions(OFFICE, office_operations(), blocked))
    registry.register_all(_connector(CHAT, _CHAT_TOOLS))
    registry.register_all(_connector(NOTES, _NOTES_TOOLS))
    return registry


def world_skills() -> list[dict]:
    """The built-in skills as the service gives them to the search."""
    folder = Path(skills_package.__file__).resolve().parent.parent / "assets" / "skills"
    rows = []
    for entry in sorted(folder.iterdir()):
        if not entry.is_dir():
            continue
        skill = load_skill_manifest(entry, "packaged")
        rows.append(
            {
                "name": skill.name,
                "description": skill.description,
                "triggers": list(skill.triggers),
                "required_tools": list(skill.required_tools),
                "available": True,
                "active": False,
            }
        )
    return rows


def world_context(tmp_path: Path) -> ToolContext:
    """A conversation without a language server, a pseudo-terminal, a desktop or
    another environment: their tools cannot run in it."""
    root = tmp_path / "work"
    root.mkdir(exist_ok=True)
    host = object()
    return ToolContext(
        session_id="s-search",
        kind="CHAT",
        cwd=root,
        project_root=None,
        user_home=tmp_path,
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(read_root=root, write_roots=(root,)),
        limits=ProcessLimits(),
        artifact_root=tmp_path / "artifacts",
        clock=FakeClock(),
        exposure=ToolExposure(),
        browser=host,
        memory=host,
        context_retrieval=host,
        validation=host,
        processes=host,
    )


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.registry = world_registry()
        self.ctx = world_context(tmp_path)
        self.registry.context = self.ctx
        self.skills = world_skills()
        self.tool = capability_search_tool(self.registry, skills=lambda: self.skills)

    def search(self, query: str, **arguments) -> dict:
        return self.tool.handler({"query": query, **arguments}, self.ctx).data


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    # Git and ssh are here whatever the machine the test runs on.
    monkeypatch.setattr("rinari.tools.availability.shutil.which", lambda name, **_: name)
    return World(tmp_path)


def _shown(data: dict) -> list[str]:
    return [row["name"] for row in data["results"]] + [
        f"skill:{row['name']}" for row in data["skills"]
    ]


def suggested(data: dict) -> str | None:
    """What an answer tells the model to use first: the first thing its guidance
    names without saying that it cannot run, else its first result."""
    said = data["guidance"]
    places = {}
    for name in _shown(data):
        quoted = f"'{name.removeprefix('skill:')}'" if name.startswith("skill:") else name
        for found in re.finditer(rf"(?<![\w.]){re.escape(quoted)}(?![\w])", said):
            if not re.match(r"[^.]*\bcannot\b", said[found.end() :]):
                places[name] = min(places.get(name, found.start()), found.start())
    if places:
        return min(places, key=places.get)
    if re.search(r"cannot be (called|used)|needs its MCP server", said):
        return None
    return next(iter(_shown(data)), None)


def _among_three(data: dict, right: set[str]) -> bool:
    """Among the first three tools or skills it shows, the ones it only names too."""
    named = re.search(r"Also match, less: ([^:]*)\. More", data["guidance"])
    named = named[1].split(", ") if named else []
    tools = [row["name"] for row in data["results"]]
    skills = [f"skill:{row['name']}" for row in data["skills"]]
    known = {name.removeprefix("skill:") for name in right if name.startswith("skill:")}
    tools += [name for name in named if name not in known]
    skills += [f"skill:{name}" for name in named if name in known]
    return bool(right & {suggested(data), *tools[:3], *skills[:3]})


def _calls_to_act(data: dict, right: set[str]) -> int:
    """Searches or activations still needed before the right one can be used."""
    # Not there: another search, and then its card. Named: the search of its name.
    named = {name.rsplit(".", 1)[-1] for name in data.get("names", ())}
    named |= {name for family in data.get("families", ()) for name in family["such_as"]}
    named = named & {name.rsplit(".", 1)[-1] for name in right} or any(
        name in re.findall(r"[\w.]*\w", data["guidance"]) for name in right
    )
    best = 1 if named else 2
    for row in data["results"]:
        if row["name"] in right:
            best = min(best, 0 if row.get("in_list") or "how_to_call" in row else 1)
    if any(f"skill:{row['name']}" in right for row in data["skills"]):
        best = 0
    return best


def measure(world: World, tasks: list[tuple], language: str) -> dict:
    """What the search reaches over some requests in one language."""
    found = {"first": 0, "three": 0, "stopped": 0, "bytes": 0, "calls": 0, "wrong": []}
    for task in tasks:
        query, right = task[LANGUAGES.index(language)], {full_name(n) for n in task[3].split()}
        data = world.search(query)
        pick = suggested(data)
        found["first"] += pick in right
        found["three"] += _among_three(data, right)
        found["stopped"] += pick in cannot_run(world)
        found["bytes"] += len(json.dumps(data, ensure_ascii=False).encode())
        found["calls"] += _calls_to_act(data, right)
        if pick not in right:
            found["wrong"].append((query, pick, sorted(right)))
    total = len(tasks)
    return found | {
        "first": found["first"] / total,
        "three": found["three"] / total,
        "bytes": found["bytes"] / total,
        "calls": found["calls"] / total,
    }


def cannot_run(world: World) -> set[str]:
    stopped = {
        name
        for name in world.registry.names()
        if name.startswith(("lsp.", "pty.", "environment.", "goal.", "desktop."))
    }
    return stopped | {full_name("office:delete_customer"), "skill:computer-use"}


HALVES = {"tune": TASKS[::2], "held": TASKS[1::2]}

# What the search reaches in each half and language: the right one suggested
# first, the right one among the first three, how many of the 35 requests get
# something that cannot run suggested, the mean bytes of an answer, and how many
# more calls it takes on average before the right one can be used.
REACHED = {
    # 50 bytes more than when it was tuned: what the best one does not say is told,
    # and what does say it is shown.
    ("tune", "en"): (0.94, 1.00, 0, 1_120, 0.03),
    ("tune", "es"): (0.43, 0.54, 0, 1_750, 0.75),
    ("tune", "de"): (0.34, 0.49, 0, 1_500, 0.97),
    ("held", "en"): (0.83, 0.91, 0, 1_550, 0.12),
    # A connector named in a language its tools do not speak is answered with its
    # families: before, the right one was at times in the first rows of its alphabet.
    # And one request went first (0.49) by words that only look like the ones it has:
    # that is a guess now, and it does not count for more than what is said.
    ("held", "es"): (0.46, 0.57, 0, 1_800, 0.74),
    ("held", "de"): (0.37, 0.46, 0, 1_500, 1.03),
}
# The same for the exact name of a tool, over every registered one.
EXACT_BYTES = 950


@pytest.mark.parametrize(("half", "language"), REACHED)
def test_the_search_finds_what_a_request_needs(world, half, language) -> None:
    first, three, stopped, size, calls = REACHED[half, language]
    found = measure(world, HALVES[half], language)
    # The half that only measures never says which ones went wrong: looking at
    # them is tuning on it.
    wrong = found.pop("wrong") if half == "tune" else found.pop("wrong") and "held out"
    assert round(found["first"], 2) >= first, (found, wrong)
    assert round(found["three"], 2) >= three, (found, wrong)
    assert found["stopped"] <= stopped, (found, wrong)
    assert found["bytes"] <= size, found
    assert round(found["calls"], 2) <= calls, found


def test_the_exact_name_of_any_tool_finds_it_first(world) -> None:
    sizes = []
    for name in world.registry.names():
        data = world.search(name)
        assert data["results"][0]["name"] == name
        sizes.append(len(json.dumps(data, ensure_ascii=False).encode()))
    assert sum(sizes) / len(sizes) <= EXACT_BYTES


# ---------------------------------------------------------------------------
# How much an answer carries: one full card when the request asks for one thing.
# Every search came with ten long rows, three schemas and five skills, whatever
# was asked: an exact name cost 5,600 bytes.
# ---------------------------------------------------------------------------


def _with_card(data: dict) -> list[str]:
    return [row["name"] for row in data["results"] if "how_to_call" in row]


def test_an_exact_name_brings_its_card_and_nothing_else(world) -> None:
    data = world.search("browser.open")
    (row,) = data["results"]
    assert row["how_to_call"]["parameters"] == world.registry.get("browser.open").input_schema
    assert row["how_to_call"]["call"]["arguments"]["name"] == "browser.open"
    assert row["available"] is True and data["skills"] == []
    assert "in words to see others" in data["guidance"]
    # One in the list has its schema there already.
    listed = world.search("fs.read")
    assert [r["name"] for r in listed["results"]] == ["fs.read"] and not _with_card(listed)
    assert "fs.read. It is in your list: call it directly." in listed["guidance"]
    # Several names, a card for each.
    several = world.search("git.log, browser.click, web.download")
    assert [row["name"] for row in several["results"]] == [
        "git.log",
        "browser.click",
        "web.download",
    ]


def test_a_request_for_one_thing_brings_one_card_and_names_the_rest(world) -> None:
    wanted = full_name("office:create_invoice")
    data = world.search("create an invoice for a customer")
    assert [row["name"] for row in data["results"]] == _with_card(data) == [wanted]
    assert f"Best match: {wanted}. Run it through tool.call" in data["guidance"]
    others = data["guidance"].split("Also match, less: ")[1]
    assert others.count("mcp.Back_Office.") == 3 and "limit 20" in others
    # And the way to see them works: they come short, the one card stays.
    wide = world.search("create an invoice for a customer", limit=20)
    assert len(wide["results"]) == 20 and _with_card(wide) == [wanted]
    # The default given by hand is no request for more.
    assert len(world.search("create an invoice for a customer", limit=10)["results"]) == 1


def test_an_ambiguous_request_brings_short_rows_and_a_card_for_the_nearest(world) -> None:
    both = world.search("ssh")
    assert _with_card(both) == ["ssh.inspect", "ssh.run"]
    many = world.search("invoice")
    cards = _with_card(many)
    assert len(many["results"]) > len(cards) >= 1 and len(cards) <= 3
    assert "gives it when you search its exact name" in many["guidance"]
    short = [row for row in many["results"] if "how_to_call" not in row]
    # What a call would meet is said when it may not run, and in the full card.
    assert all(set(row) == {"name", "description", "in_list"} for row in short), short
    assert max(len(json.dumps(row).encode()) for row in short) < 260


def test_the_cards_of_an_answer_have_a_size(world) -> None:
    """Three long schemas were most of an answer: after enough of them the rest
    come short, and the first always comes whole."""
    big = {f"field_{i}": {"type": "string", "description": "x" * 60} for i in range(40)}
    world.registry.register_all(
        [
            replace(
                world.registry.get("browser.click"),
                name=f"zeta.quark_{name}",
                description="Turn the quark.",
                input_schema={"type": "object", "properties": big},
            )
            for name in ("one", "two", "three")
        ]
    )
    data = world.search("quark")
    assert len(data["results"]) == 3 and _with_card(data) == ["zeta.quark_one"]
    # Nor does a long one come after a short one: what is left has to hold it.
    small = replace(
        world.registry.get("browser.click"),
        name="alpha.quark_zero",
        description="Turn the quark.",
        input_schema={"type": "object", "properties": {}},
    )
    world.registry.register(small)
    data = world.search("quark")
    assert len(data["results"]) == 4 and _with_card(data) == ["alpha.quark_zero"]


def test_what_matches_the_same_is_for_the_model_to_choose(world) -> None:
    """«agent» said «Best match: agent.cancel. Run it»: the first of the alphabet
    among seven that the request does not tell apart."""
    data = world.search("agent")
    assert "agent.cancel, agent.message, agent.result and" in data["guidance"]
    assert "match alike: choose by what each one does" in data["guidance"]
    assert "Best match" not in data["guidance"]
    assert "ssh.inspect, ssh.run match alike" in world.search("ssh")["guidance"]
    # One more word that only one of them carries, and there is a best one again.
    assert "Best match: agent.cancel" in world.search("cancel an agent")["guidance"]


# ---------------------------------------------------------------------------
# What cannot run here is found, with what stops it, and never suggested.
# ---------------------------------------------------------------------------


def _row(data: dict, name: str) -> dict:
    rows = [*data["results"], *({**r, "name": f"skill:{r['name']}"} for r in data["skills"])]
    return next(row for row in rows if row["name"] == name)


@pytest.mark.parametrize(("query", "answer"), STOPPED)
def test_what_cannot_run_is_found_and_never_suggested(world, query, answer) -> None:
    data, name = world.search(query), full_name(answer)
    row = _row(data, name)
    assert row["available"] is False and row["reason"]
    assert "how_to_call" not in row and "how_to_use" not in row
    # The guidance names it with what stops it, and something else, if anything,
    # as what to use.
    assert "cannot be" in data["guidance"] and row["reason"] in data["guidance"]
    assert suggested(data) not in cannot_run(world)


def test_what_the_owner_blocked_is_for_the_owner_not_for_another_tool(world) -> None:
    data = world.search("delete a customer")
    assert suggested(data) is None and not _with_card(data)
    assert "only they can allow it there" in data["guidance"]


def test_a_read_only_conversation_is_offered_only_what_reads(world) -> None:
    """The tools were judged by what they need, not by the conversation's mode:
    «write a file» said fs.write, and the skill that edits code said activate me."""
    asked = {"write a file": "fs.write", "refactor a module": "skill:refactor"}
    for query, name in asked.items():
        assert suggested(world.search(query)) == name
    world.ctx = replace(world.ctx, profile=PermissionProfile.READ_ONLY)
    for query, name in asked.items():
        data = world.search(query)
        assert suggested(data) != name
        assert _row(data, name)["available"] is False
        assert "The owner can change the permissions" in _row(data, name)["reason"]
    assert suggested(world.search("read a file")) == "fs.read"
    # A connector says it as before, and activating says the same as searching.
    assert suggested(world.search("create an invoice for a customer")) is None
    activate = world.registry.get("capability.activate").handler
    refused = activate({"names": ["browser.open"]}, world.ctx)
    assert not refused.ok and "read-only" in refused.error.message


def test_with_the_network_off_nothing_that_needs_it_is_offered(world) -> None:
    """The mode of the network is the owner's own setting: the search judged with
    none, and offered what every call would refuse."""
    assert suggested(world.search("web.search")) == "web.search"
    world.ctx = replace(world.ctx, network=NetworkGuard(NetworkPolicy(mode="off")))
    data = world.search("web.search")
    assert suggested(data) is None and _row(data, "web.search")["available"] is False
    reason = _row(data, "web.search")["reason"]
    assert "network is disabled" in reason and "turn it on in the settings" in reason
    assert suggested(world.search("read a file")) == "fs.read"
    # Asked before each one, it still runs.
    world.ctx = replace(world.ctx, network=NetworkGuard(NetworkPolicy(mode="ask")))
    assert suggested(world.search("web.search")) == "web.search"


def test_a_turn_another_agent_started_is_offered_only_what_reads(world) -> None:
    assert suggested(world.search("agent.spawn")) == "agent.spawn"
    world.ctx = replace(world.ctx, origin_kind="peer")
    data = world.search("agent.spawn")
    assert suggested(data) is None
    assert "another agent's message" in _row(data, "agent.spawn")["reason"]
    assert suggested(world.search("fs.read")) == "fs.read"


def test_the_name_of_a_large_connector_gives_all_it_has_by_families(world) -> None:
    """Ten rows and three schemas, the first by the alphabet, whatever it had."""
    data = world.search("Back Office")
    total = sum(row["tools"] for row in data["families"]) + len(data["names"])
    assert total == len(office_operations()) == 120
    assert len(json.dumps(data).encode()) < 2_300
    # The one the others do not let guess: every family has a list.
    invoices = next(row for row in data["families"] if row["family"] == "invoice")
    assert invoices == {
        "family": "invoice",
        "tools": 8,
        "such_as": ["mark_invoice_paid", "send_invoice"],
    }
    family = [row["name"] for row in world.search("mcp.Back_Office invoice")["results"]]
    assert {full_name("office:send_invoice"), full_name("office:list_invoices")} <= set(family)
