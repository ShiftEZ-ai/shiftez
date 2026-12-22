"""What the browser may say about itself: closed vocabularies for interaction breadcrumbs and client telemetry.

Nothing here tries to recognise personal data. A label, title, route part or error text is kept only when it is made of
words this module lists; everything else becomes ``…``, ``[record]`` or ``[details redacted]``. The browser applies the
same lists before anything is kept (generated.ts), and the schemas apply them again, so a name or a typed value cannot
be stored whichever client sends it. Every function returns its own output unchanged.
"""
import re
from urllib.parse import unquote

# Known pages, tabs, legacy page aliases and literal subroutes; never record IDs or query values.
APP_ROUTE_PARTS: tuple[str, ...] = (
    "access", "audit", "availability", "benchmark", "bulk", "calendar", "configuration", "data", "delivery", "directory", "exports",
    "fairness", "feedback", "governance", "history", "home", "imports", "inbox", "insights", "issues",
    "operations", "overview", "people", "planner", "programmes", "published", "related", "reports", "requests",
    "routes", "rules", "schedule", "setup", "swaps", "system", "telemetry", "timeline", "today", "workload",
)
ROUTE_PARTS = frozenset(APP_ROUTE_PARTS)
MAX_ROUTE_PARTS = 6

# Words a control's label or a dialog's title may keep. Words that are also common names (Mark, Grant, Day, Page, Rose)
# stay out, so a name never survives by being a word.
BREADCRUMB_WORDS: tuple[str, ...] = tuple(sorted({*APP_ROUTE_PARTS, *"""
    a about absence accept account action actions activate add added adjustment advisory again all an and announcement
    announcements any app apply approval approvals approve approved archive archived area as ask assign assignment at
    auto-schedule back baseline board breakdown browse by cancel capture card cards change changed changes check checked
    choose clear clinic clinics close code collapse colour column columns compare condition conditions confirm connect
    contact contacts continue copy cover create current custom date dates decline default defaults delete department
    desktop details device dialog disable discard dismiss download draft drafts due duplicate duties duty edit email
    enable end error errors event events everyone exception exceptions expand export fewer file files filter filters
    find finish fix for from full generate go group groups help hide hours impact import in include install integration
    integrations invite issue issues item items job jobs keep kind label later layers layout leave less link linked list
    load location locations menu message messages month months more move my name new next no note notes notification
    notifications of off offer on open option options or order other out panel password pause people period person phone
    pin places preview previous print priority problem profile programme propose publish quota quotas range rank ranks
    read reason record redo refresh reject reload remove rename replace report request reset resize restore results
    resume retire retry return review role roles rota rotas rotation rotations row rows rule run save saved schedule
    score screen screenshot search section select selected send service services session sessions set settings share
    show sidebar sign sign-in sign-out skill skills sort staff staffing start status step stop submit subscribe
    subscription suggestion supervisor swap switch system table tag tags target targets team template test the theme
    this time timing title to toggle tomorrow tools try type types undo unpin unsaved up update upload use validate
    version versions view views week weeks why widget wish wishes with withdraw without yesterday your zoom
    """.split()}))
_WORDS = frozenset(BREADCRUMB_WORDS)
MAX_LABEL_WORDS = 12
_LABEL_EDGES = re.compile(r"^[^A-Za-z]+|[^A-Za-z]+$")

# An action names the kind of control used, never its value.
BREADCRUMB_CONTROLS: tuple[str, ...] = (
    "button", "checkbox", "field", "form", "link", "menuitem", "option", "radio", "summary", "switch", "tab")
BREADCRUMB_DIALOGS: tuple[str, ...] = ("dialog opened", "dialog closed", "panel opened", "panel closed")
ERROR_SOURCES: tuple[str, ...] = (
    "auto-schedule", "console", "message shown", "network", "notice", "rota check", "session", "uncaught error",
    "unhandled rejection")

REDACTED = "[details redacted]"
_PATH = r"[A-Za-z_$][\w$]{0,59}(?:\.[A-Za-z_$][\w$]{0,59}){0,5}(?:\(\.\.\.\))?"
ERROR_NAMES: tuple[str, ...] = (
    "AbortError", "ApiError", "DataCloneError", "Error", "EvalError", "HierarchyRequestError", "InvalidStateError",
    "NetworkError", "NotAllowedError", "NotFoundError", "QuotaExceededError", "RangeError", "ReferenceError",
    "SecurityError", "SyntaxError", "TimeoutError", "TypeError", "UnavailableChange")
# The browser engines' own fixed sentences: only code identifiers vary in them. JavaScript and Python read these alike.
CLIENT_ERROR_PATTERNS: tuple[str, ...] = (
    r"Cannot (?:read|set) propert(?:y|ies) of (?:null|undefined)(?: \((?:reading|setting) '" + _PATH + r"'\))?",
    r"can't access property \"" + _PATH + r"\", " + _PATH + r" is (?:null|undefined)",
    _PATH + r" is (?:not a function|not defined|not iterable|not a constructor|null|undefined)",
    r"(?:null|undefined) is not an object(?: \(evaluating '" + _PATH + r"'\))?",
    r"Cannot access '" + _PATH + r"' before initialization",
    r"Assignment to constant variable\.?",
    r"Maximum call stack size exceeded\.?",
    r"too much recursion",
    r"Invalid (?:array length|time value|date|Date)",
    r"Converting circular structure to JSON",
    r"Unexpected end of (?:JSON )?input",
    r"Failed to fetch(?: dynamically imported module)?",
    r"(?:error loading|Importing a) (?:dynamically imported module|module script failed\.?)",
    r"Load failed",
    r"NetworkError when attempting to fetch resource\.?",
    r"(?:The operation was aborted|The user aborted a request|signal is aborted without reason)\.?",
    r"ResizeObserver loop (?:completed with undelivered notifications|limit exceeded)\.?",
    r"Script error\.?",
    r"[A-Z][A-Z0-9_]{2,59}",  # this application's own error codes
)
_ERROR_PREFIX = re.compile(r"^(?:Uncaught (?:\(in promise\) )?)?(?:(" + "|".join(ERROR_NAMES) + r")\b:? ?)?")
_KNOWN_ERROR = re.compile("|".join(f"(?:{pattern})" for pattern in CLIENT_ERROR_PATTERNS), re.ASCII)

_API_TARGET = re.compile(r"(GET|HEAD|POST|PUT|PATCH|DELETE) (/[^\s?#]*)", re.ASCII)
_API_SEGMENT = re.compile(r"[a-z][a-z_-]{0,39}")
# A segment after one of these is a credential whatever it looks like.
CREDENTIAL_SEGMENTS: tuple[str, ...] = ("invite", "reset", "calendar", "account-links")
_API_DETAIL = re.compile(r"(?:[1-5]\d\d|no response)(?: · \d{1,7} ms)?(?: · [0-9a-f]{16,64})?", re.ASCII)
_RELEASE = re.compile(r"v?\d+\.\d+\.\d+(?:-(?:alpha|beta|rc|dev)(?:\.\d+)?)?(?:\+[0-9a-f]{7,40})?", re.ASCII)


def route_template(route: str) -> str:
    """``#people/<id>?q=…`` → ``/people/[record]``: known page words only, without the query."""
    path = unquote(route.removeprefix("#").split("?", 1)[0].split("#", 1)[0])
    parts = [part for part in path.split("?", 1)[0].split("#", 1)[0].split("/") if part]
    return "/" + "/".join(part if part in ROUTE_PARTS else "[record]" for part in parts)


def static_label(text: str | None) -> str | None:
    """The listed words of a label, others as one ``…``; None when no listed word is left."""
    kept: list[str] = []
    for token in (text or "").split()[:MAX_LABEL_WORDS]:
        word = _LABEL_EDGES.sub("", token)
        word = word if word.lower() in _WORDS else "…"
        if word != "…" or kept[-1:] != ["…"]:
            kept.append(word)
    return " ".join(kept) if any(word != "…" for word in kept) else None


def safe_client_error(text: str | None) -> str:
    """The error's class and, only for an engine's fixed sentence or an application code, its words."""
    text = " ".join((text or "").split())
    prefix = _ERROR_PREFIX.match(text)
    name, said = prefix[1] or "Error", text[prefix.end():]
    if said == REDACTED or not _KNOWN_ERROR.fullmatch(said):
        said = REDACTED
    return f"{name}: {said}"


def api_target(target: str) -> str:
    found = _API_TARGET.fullmatch(target)
    if not found:
        return "[redacted]"
    parts, private = [], False
    for part in found[2].split("/")[1:]:
        parts.append(part if part == "[id]" or not private and _API_SEGMENT.fullmatch(part) else "[id]")
        private = part in CREDENTIAL_SEGMENTS
    return f"{found[1]} /" + "/".join(parts)


def safe_release(value: str) -> str:
    return value if _RELEASE.fullmatch(value) else "unknown"


def safe_breadcrumb(kind: str, target: str, detail: str | None) -> tuple[str, str | None]:
    """One breadcrumb's target and detail, from this module's lists only."""
    if kind == "route":
        return route_template(target), None
    if kind == "action":
        return target if target in BREADCRUMB_CONTROLS else "control", static_label(detail)
    if kind == "dialog":
        return target if target in BREADCRUMB_DIALOGS else "dialog", static_label(detail)
    if kind == "api":
        return api_target(target), detail if detail and _API_DETAIL.fullmatch(detail) else None
    return target if target in ERROR_SOURCES else "unknown", safe_client_error(detail)
