import json
from pathlib import Path

import pytest

from fakes import TO_URI, phone_line, web_line, write_config
from keel_channels.config import DEFAULT_LIMITS, ConfigError, load_config

ROOT = Path(__file__).resolve().parents[1]


def test_example_config_loads_and_shows_default_limits():
    config = load_config(ROOT / "examples" / "gateway-config.example.json",
                         routes_path=ROOT / "examples" / "phone-routes.example.json")
    assert [l.line_id for l in config.lines] == ["support-phone", "web-voice", "web-chat"]
    for line in config.lines:
        assert line.limits == DEFAULT_LIMITS
        assert line.public_view()["limits"] == {
            "max_conversation_seconds": 600, "max_active_conversations": 4,
            "max_tool_calls": 32, "tool_timeout_seconds": 75,
        }
    assert config.lines[0].blocked_reason is None
    assert config.digest.startswith("sha256:")


def test_example_config_matches_published_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((ROOT / "gateway-config.schema.json").read_text())
    example = json.loads((ROOT / "examples" / "gateway-config.example.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(example)
    broken = json.loads(json.dumps(example))
    del broken["lines"][0]["session_budget_micros"]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(schema).validate(broken)


def _load(tmp_path, lines, routes=None):
    if routes is None and any(l["kind"] == "phone_sip" for l in lines):
        routes = {"support-phone": {"to_uris": [TO_URI]}}
    return load_config(write_config(tmp_path, lines=lines, routes=routes))


def test_unknown_field_refused(tmp_path):
    with pytest.raises(ConfigError, match="unknown field"):
        _load(tmp_path, [web_line(surprise=True)])


def test_budget_has_no_default(tmp_path):
    with pytest.raises(ConfigError, match="session_budget_micros"):
        _load(tmp_path, [web_line(session_budget_micros=None)])


def test_secret_looking_value_refused(tmp_path):
    line = web_line()
    line["tools"] = [dict(line["tools"][0], description="key sk-abcdefghijklmnop")]
    with pytest.raises(ConfigError, match="looks like a secret"):
        _load(tmp_path, [line])


def test_keel_key_in_config_refused(tmp_path):
    with pytest.raises(ConfigError, match="agent_key_secret"):
        _load(tmp_path, [web_line(agent_key_secret="keel_sk_" + "x" * 30)])


@pytest.mark.parametrize("opening, blocked", [
    (None, "opening_line_required"),
    ("", "opening_line_required"),
    ("<your AI disclosure text>", "opening_line_required"),
    ("REPLACE with your text", "opening_line_required"),
    ("none", None),
    ("Hi, you are talking with an AI assistant.", None),
])
def test_phone_line_needs_an_opening_line(tmp_path, opening, blocked):
    config = _load(tmp_path, [phone_line(opening_line=opening)])
    assert config.lines[0].blocked_reason == blocked


def test_phone_line_needs_a_route_file(tmp_path):
    path = write_config(tmp_path, lines=[phone_line()], routes=None)
    with pytest.raises(ConfigError, match="phone_routes_file"):
        load_config(path)


def test_phone_line_without_route_is_blocked(tmp_path):
    config = _load(tmp_path, [phone_line()], routes={})
    assert config.lines[0].blocked_reason == "phone_route_missing"


def test_limits_can_be_changed_within_bounds(tmp_path):
    config = _load(tmp_path, [web_line(limits={"max_active_conversations": 1})])
    assert config.lines[0].limits["max_active_conversations"] == 1
    assert config.lines[0].limits["max_conversation_seconds"] == 600
    with pytest.raises(ConfigError, match="max_tool_calls"):
        _load(tmp_path, [web_line(limits={"max_tool_calls": -1})])


def test_keel_url_must_be_https(tmp_path):
    path = write_config(tmp_path, lines=[web_line()])
    raw = json.loads(path.read_text())
    raw["keel_api_url"] = "http://api.example.com"
    path.write_text(json.dumps(raw))
    with pytest.raises(ConfigError, match="keel_api_url"):
        load_config(path)


def test_instructions_path_cannot_escape(tmp_path):
    with pytest.raises(ConfigError, match="instructions_file"):
        _load(tmp_path, [web_line(instructions_file="../etc/passwd")])
