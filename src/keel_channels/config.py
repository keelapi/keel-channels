"""Load and check gateway-config.json and the local phone routes file.

Neither file holds a secret. Each line names the environment variable (your
platform's secret store) that holds its Keel key; the key itself never appears
in a file. Unknown keys are refused rather than ignored, so a typo cannot
silently switch a safety setting off.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

CONFIG_VERSION = "keel.channels_config.v1"
ROUTES_VERSION = "keel.channels_phone_routes.v1"

KINDS = {
    # kind -> the providers that kind may use
    "phone_sip": {"openai_live_sip"},
    "browser_voice": {"openai_realtime_webrtc"},
    "chat": {"openai_realtime_webrtc"},
}

# Shown on /health and by `keel-channels check-config`. A customer can change
# every one of them; none is hidden.
DEFAULT_LIMITS = {
    "max_conversation_seconds": 600,
    "max_active_conversations": 4,
    "max_tool_calls": 32,
    "tool_timeout_seconds": 75,
}
LIMIT_BOUNDS = {
    "max_conversation_seconds": (30, 14_400),
    "max_active_conversations": (1, 256),
    "max_tool_calls": (0, 1024),
    "tool_timeout_seconds": (5, 600),
}

# What the agent is told to say when Keel's answer is not a plain "done".
# Each one can be replaced per line under "messages".
DEFAULT_MESSAGES = {
    "pending_review": (
        "That needs approval from a person before it can happen. Nothing has "
        "happened yet. If it is approved while we are still talking, I will tell you."
    ),
    "not_allowed": "That is not allowed, so nothing was done.",
    "not_done": "I could not do that right now, so nothing was done.",
    "outcome_unknown": (
        "I could not confirm whether that went through. Please do not rely on it; "
        "someone will need to check."
    ),
    "approved_done": "The request that was waiting for approval was approved and is now done.",
    "approved_not_done": "The request that was waiting for approval was not approved, so nothing was done.",
}

LINE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{2,127}\Z")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,191}\Z")
TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
SERVER_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
PHONE = re.compile(r"\+[1-9][0-9]{6,14}\Z")
SIP_URI = re.compile(
    r"sips?:[A-Za-z0-9+_.~-]+@[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:;[A-Za-z0-9=._-]+)*\Z"
)
# A value that looks like a credential must never sit in a config file.
SECRET_LOOKING = re.compile(
    r"(sk-[A-Za-z0-9_-]{8,}|whsec_|keel_(sk|live|test)_|-----BEGIN|AKIA[0-9A-Z]{12})"
)
PLACEHOLDER = re.compile(r"(<[^>]*>|REPLACE|CHANGE_ME|TODO|FIXME)", re.I)

LINE_KEYS_ALL = {
    "line_id", "kind", "provider", "model", "agent_key_secret", "instructions_file",
    "tools", "session_budget_micros", "limits", "messages", "opening_line",
}
LINE_KEYS_BY_KIND = {
    "phone_sip": LINE_KEYS_ALL | {"backend_model", "voice"},
    "browser_voice": LINE_KEYS_ALL | {"voice", "access"},
    "chat": LINE_KEYS_ALL | {"access"},
}
LINE_REQUIRED_BY_KIND = {
    "phone_sip": {
        "line_id", "kind", "provider", "model", "backend_model", "voice",
        "agent_key_secret", "instructions_file", "tools", "session_budget_micros",
        "opening_line",
    },
    "browser_voice": {
        "line_id", "kind", "provider", "model", "voice", "agent_key_secret",
        "instructions_file", "tools", "session_budget_micros", "access",
    },
    "chat": {
        "line_id", "kind", "provider", "model", "agent_key_secret",
        "instructions_file", "tools", "session_budget_micros", "access",
    },
}


class ConfigError(ValueError):
    """The configuration is not usable. The message names the field."""


@dataclass(frozen=True)
class ToolSpec:
    name: str  # the function name the model sees
    server: str  # the MCP server registered in Keel
    tool: str  # the tool name on that server
    description: str
    parameters: dict[str, Any]

    def definition(self) -> dict[str, Any]:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": copy.deepcopy(self.parameters),
        }


@dataclass(frozen=True)
class Line:
    line_id: str
    kind: str
    provider: str
    model: str
    agent_key_secret: str
    instructions: str
    tools: tuple[ToolSpec, ...]
    session_budget_micros: int
    limits: dict[str, int]
    messages: dict[str, str]
    opening_line: str | None  # None = not written yet; "none" = no opening line
    backend_model: str | None = None
    voice: str | None = None
    access: str | None = None
    # From the local phone routes file, never from gateway-config.json.
    to_uris: tuple[str, ...] = ()
    allowed_callers: tuple[str, ...] | None = None
    blocked_reason: str | None = None  # set when the line may not take conversations

    def tool(self, name: str) -> ToolSpec | None:
        for spec in self.tools:
            if spec.name == name:
                return spec
        return None

    def public_view(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "kind": self.kind,
            "provider": self.provider,
            "model": self.model,
            **({"backend_model": self.backend_model} if self.backend_model else {}),
            "tools": [{"name": t.name, "server": t.server, "tool": t.tool} for t in self.tools],
            "session_budget_micros": self.session_budget_micros,
            "limits": dict(self.limits),
            "opening_line": (
                "not_written" if self.opening_line is None
                else "none" if self.opening_line == "none" else "written"
            ),
            **({"access": self.access} if self.access else {}),
        }


@dataclass(frozen=True)
class Config:
    keel_api_url: str
    project_id: str
    lines: tuple[Line, ...]
    digest: str
    phone_routes_file: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    def line(self, line_id: str) -> Line | None:
        for line in self.lines:
            if line.line_id == line_id:
                return line
        return None


def _fail(where: str, why: str) -> None:
    raise ConfigError(f"{where}: {why}")


def _no_secrets(value: Any, where: str) -> None:
    if isinstance(value, str):
        if SECRET_LOOKING.search(value):
            _fail(where, "looks like a secret; put secrets in your platform's secret store, never in this file")
    elif isinstance(value, dict):
        for k, v in value.items():
            _no_secrets(v, f"{where}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _no_secrets(v, f"{where}[{i}]")


def _exact_keys(obj: Any, allowed: set[str], required: set[str], where: str) -> None:
    if not isinstance(obj, dict):
        _fail(where, "must be an object")
    unknown = set(obj) - allowed
    if unknown:
        _fail(where, f"unknown field(s) {sorted(unknown)}")
    missing = required - set(obj)
    if missing:
        _fail(where, f"missing field(s) {sorted(missing)}")


def _string(value: Any, where: str, pattern: re.Pattern[str] | None = None, max_len: int = 512) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        _fail(where, f"must be a non-empty string of at most {max_len} characters")
    if pattern is not None and not pattern.fullmatch(value):
        _fail(where, f"has an invalid format: {value!r}")
    return value


def _keel_url(value: Any) -> str:
    value = _string(value, "keel_api_url")
    parts = urlsplit(value)
    local = parts.hostname in ("localhost", "127.0.0.1")
    if (
        parts.scheme not in ("https", "http")
        or (parts.scheme == "http" and not local)
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or parts.path not in ("", "/")
    ):
        _fail("keel_api_url", "must be an https origin with no path, such as https://api.keelapi.com")
    return value.rstrip("/")


def _tool(spec: Any, where: str) -> ToolSpec:
    _exact_keys(spec, {"server", "tool", "name", "description", "parameters"},
                {"server", "tool", "description", "parameters"}, where)
    server = _string(spec["server"], where + ".server", SERVER_REF, 128)
    tool = _string(spec["tool"], where + ".tool", TOOL_NAME, 64)
    name = _string(spec.get("name", tool), where + ".name", TOOL_NAME, 64)
    description = _string(spec["description"], where + ".description", None, 1024)
    params = spec["parameters"]
    if not isinstance(params, dict) or params.get("type") != "object":
        _fail(where + ".parameters", 'must be a JSON Schema object ({"type": "object", ...})')
    if len(json.dumps(params)) > 16_000:
        _fail(where + ".parameters", "is larger than 16 KB")
    return ToolSpec(name=name, server=server, tool=tool, description=description, parameters=params)


def _limits(value: Any, where: str) -> dict[str, int]:
    limits = dict(DEFAULT_LIMITS)
    if value is None:
        return limits
    _exact_keys(value, set(DEFAULT_LIMITS), set(), where)
    for key, v in value.items():
        lo, hi = LIMIT_BOUNDS[key]
        if type(v) is not int or not lo <= v <= hi:
            _fail(f"{where}.{key}", f"must be a whole number from {lo} to {hi}")
        limits[key] = v
    return limits


def _messages(value: Any, where: str) -> dict[str, str]:
    messages = dict(DEFAULT_MESSAGES)
    if value is None:
        return messages
    _exact_keys(value, set(DEFAULT_MESSAGES), set(), where)
    for key, v in value.items():
        messages[key] = _string(v, f"{where}.{key}", None, 600)
    return messages


def _opening_line(value: Any, where: str) -> str | None:
    """None means "not written yet": the line will not answer."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value == "none":
        return "none"
    if PLACEHOLDER.search(value) or len(value) > 600:
        return None
    return value


def _line(raw: Any, index: int, base_dir: Path) -> Line:
    where = f"lines[{index}]"
    if not isinstance(raw, dict):
        _fail(where, "must be an object")
    kind = raw.get("kind")
    if kind not in KINDS:
        _fail(where + ".kind", f"must be one of {sorted(KINDS)}")
    _exact_keys(raw, LINE_KEYS_BY_KIND[kind], LINE_REQUIRED_BY_KIND[kind] - {"opening_line"}, where)
    line_id = _string(raw["line_id"], where + ".line_id", LINE_ID, 63)
    where = f"lines[{line_id}]"
    provider = raw["provider"]
    if provider not in KINDS[kind]:
        _fail(where + ".provider", f"must be one of {sorted(KINDS[kind])} for kind {kind}")
    model = _string(raw["model"], where + ".model", MODEL, 192)
    backend_model = (
        _string(raw["backend_model"], where + ".backend_model", MODEL, 192)
        if kind == "phone_sip" else None
    )
    voice = _string(raw["voice"], where + ".voice", MODEL, 192) if "voice" in raw else None
    access = None
    if kind in ("browser_voice", "chat"):
        access = raw["access"]
        if access not in ("page_token", "public"):
            _fail(where + ".access", 'must be "page_token" or "public"')
    key_secret = _string(raw["agent_key_secret"], where + ".agent_key_secret", ENV_NAME, 128)
    instructions_path = Path(_string(raw["instructions_file"], where + ".instructions_file"))
    if instructions_path.is_absolute() or ".." in instructions_path.parts:
        _fail(where + ".instructions_file", "must be a path inside the config folder")
    try:
        instructions = (base_dir / instructions_path).read_text(encoding="utf-8").strip()
    except OSError:
        _fail(where + ".instructions_file", f"cannot read {instructions_path}")
    if not instructions or len(instructions) > 32_000:
        _fail(where + ".instructions_file", "must hold 1 to 32,000 characters")
    _no_secrets(instructions, where + ".instructions_file")
    tools_raw = raw["tools"]
    if not isinstance(tools_raw, list) or len(tools_raw) > 64:
        _fail(where + ".tools", "must be a list of at most 64 tools")
    tools = tuple(_tool(t, f"{where}.tools[{i}]") for i, t in enumerate(tools_raw))
    names = [t.name for t in tools]
    if len(set(names)) != len(names):
        _fail(where + ".tools", "two tools share a name; give one a different \"name\"")
    budget = raw["session_budget_micros"]
    if type(budget) is not int or not 1 <= budget <= 10_000_000_000:
        _fail(where + ".session_budget_micros",
              "is required and must be a whole number of micro-dollars (1 to 10,000,000,000); there is no default")
    opening = _opening_line(raw.get("opening_line"), where + ".opening_line")
    blocked = None
    if kind == "phone_sip" and opening is None:
        blocked = "opening_line_required"
    return Line(
        line_id=line_id, kind=kind, provider=provider, model=model,
        agent_key_secret=key_secret, instructions=instructions, tools=tools,
        session_budget_micros=budget,
        limits=_limits(raw.get("limits"), where + ".limits"),
        messages=_messages(raw.get("messages"), where + ".messages"),
        opening_line=opening, backend_model=backend_model, voice=voice, access=access,
        blocked_reason=blocked,
    )


def _routes(path: Path, phone_lines: set[str]) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _fail("phone_routes_file", f"cannot read JSON from {path}")
    _exact_keys(raw, {"version", "lines"}, {"version", "lines"}, "phone_routes_file")
    if raw["version"] != ROUTES_VERSION:
        _fail("phone_routes_file.version", f"must be {ROUTES_VERSION!r}")
    lines = raw["lines"]
    if not isinstance(lines, dict):
        _fail("phone_routes_file.lines", "must be an object keyed by line_id")
    out: dict[str, dict[str, Any]] = {}
    seen_to: set[str] = set()
    for line_id, entry in lines.items():
        where = f"phone_routes_file.lines[{line_id}]"
        if line_id not in phone_lines:
            _fail(where, "names no phone_sip line in gateway-config.json")
        _exact_keys(entry, {"to_uris", "allowed_callers"}, {"to_uris"}, where)
        to_uris = entry["to_uris"]
        if not isinstance(to_uris, list) or not 1 <= len(to_uris) <= 16:
            _fail(where + ".to_uris", "must list 1 to 16 SIP URIs")
        for uri in to_uris:
            _string(uri, where + ".to_uris", SIP_URI, 512)
            if uri in seen_to:
                _fail(where + ".to_uris", f"{uri} is listed for more than one line")
            seen_to.add(uri)
        callers = entry.get("allowed_callers")
        if callers is not None:
            if (
                not isinstance(callers, list) or not 1 <= len(callers) <= 1000
                or any(not isinstance(c, str) or not PHONE.fullmatch(c) for c in callers)
            ):
                _fail(where + ".allowed_callers", 'must be null (anyone may call) or a list of E.164 numbers like "+15550100"')
        out[line_id] = {"to_uris": tuple(to_uris), "allowed_callers": tuple(callers) if callers else None}
    return out


def load_config(path: str | Path, *, routes_path: str | Path | None = None) -> Config:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
        raw = json.loads(text)
    except OSError:
        raise ConfigError(f"cannot read {path}") from None
    except ValueError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from None
    _exact_keys(raw, {"version", "keel_api_url", "project_id", "phone_routes_file", "lines"},
                {"version", "keel_api_url", "project_id", "lines"}, "gateway-config.json")
    _no_secrets(raw, "gateway-config.json")
    if raw["version"] != CONFIG_VERSION:
        _fail("version", f"must be {CONFIG_VERSION!r}")
    keel_url = _keel_url(raw["keel_api_url"])
    try:
        project_id = str(uuid.UUID(str(raw["project_id"])))
    except ValueError:
        _fail("project_id", "must be your Keel project's UUID")
    lines_raw = raw["lines"]
    if not isinstance(lines_raw, list) or not 1 <= len(lines_raw) <= 32:
        _fail("lines", "must list 1 to 32 lines")
    lines = [_line(item, i, path.parent) for i, item in enumerate(lines_raw)]
    ids = [line.line_id for line in lines]
    if len(set(ids)) != len(ids):
        _fail("lines", "two lines share a line_id")

    phone = {line.line_id for line in lines if line.kind == "phone_sip"}
    routes_file = routes_path or raw.get("phone_routes_file")
    routes: dict[str, dict[str, Any]] = {}
    if phone:
        if not routes_file:
            _fail("phone_routes_file", "is required when there is a phone_sip line (it lists the numbers each line answers)")
        rp = Path(routes_file)
        if not rp.is_absolute():
            rp = path.parent / rp
        routes = _routes(rp, phone)
    final = []
    for line in lines:
        if line.kind == "phone_sip":
            route = routes.get(line.line_id)
            blocked = line.blocked_reason or (None if route else "phone_route_missing")
            line = Line(**{
                **line.__dict__,
                "to_uris": route["to_uris"] if route else (),
                "allowed_callers": route["allowed_callers"] if route else None,
                "blocked_reason": blocked,
            })
        final.append(line)
    digest = "sha256:" + hashlib.sha256(
        json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()
        + b"\0" + "\0".join(line.instructions for line in final).encode()
    ).hexdigest()
    return Config(
        keel_api_url=keel_url, project_id=project_id, lines=tuple(final), digest=digest,
        phone_routes_file=str(routes_file) if routes_file else None, raw=raw,
    )
