import ast
import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "ikuaiassistant"
SOURCE = (PLUGIN_DIR / "__init__.py").read_text(encoding="utf-8")

EXPECTED_TYPES = {
    "ikuai_system",
    "ikuai_online",
    "ikuai_dns",
    "ikuai_logs",
    "ikuai_who_busy",
    "ikuai_routes",
    "ikuai_device",
    "ikuai_diag",
}
RESERVED_VARS = {
    "notice", "message", "meta", "mediainfo", "torrentinfo", "transferinfo",
    "file_extension", "episodes_info", "include_raw_objects", "aggregate_music_album",
    "instance_name",
}
TYPE_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,31}")


def _literal_specs():
    tree = ast.parse(SOURCE)
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else (
            [node.target] if isinstance(node, ast.AnnAssign) and node.value is not None else []
        )
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "_NOTICE_SPECS":
                return ast.literal_eval(node.value)
    raise AssertionError("missing _NOTICE_SPECS")


def _assert_json_value(value):
    assert value is None or type(value) in (bool, int, str, float)
    if type(value) in (list, tuple):
        for item in value:
            _assert_json_value(item)
    if type(value) is dict:
        for key, item in value.items():
            assert type(key) is str
            _assert_json_value(item)


def test_command_notification_types_are_declared_with_valid_samples():
    specs = _literal_specs()
    assert len(specs) == 8
    seen = set()
    for notice_type, name, description, sample_title, sample_text, variables in specs:
        assert notice_type in EXPECTED_TYPES
        assert notice_type not in seen
        seen.add(notice_type)
        assert TYPE_PATTERN.fullmatch(notice_type)
        assert isinstance(name, str) and name.strip()
        assert isinstance(description, str) and description.strip()
        assert isinstance(sample_title, str) and sample_title.strip()
        assert isinstance(sample_text, str) and sample_text.strip()
        assert isinstance(variables, dict)
        for key, value in variables.items():
            assert key.isidentifier() and not key.startswith("_")
            assert key not in RESERVED_VARS
            _assert_json_value(value)
    assert seen == EXPECTED_TYPES
    assert "def get_notification_types" in SOURCE
    assert "PluginNotificationSample(" in SOURCE
    assert "PluginNotificationType(" in SOURCE


def test_action_command_map_covers_every_notice_type():
    tree = ast.parse(SOURCE)
    commands = None
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else (
            [node.target] if isinstance(node, ast.AnnAssign) and node.value is not None else []
        )
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "_ACTION_COMMANDS":
                commands = ast.literal_eval(node.value)
    assert isinstance(commands, dict)
    assert set(commands) == EXPECTED_TYPES
    assert all(isinstance(value, str) and value.strip() for value in commands.values())


def test_plugin_action_reply_passes_notice_contract():
    tree = ast.parse(SOURCE)
    method = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "plugin_action"
    )
    post_calls = [
        node for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "post_message"
    ]
    assert len(post_calls) == 1
    keywords = {kw.arg for kw in post_calls[0].keywords}
    assert {"notice_type", "template_vars"} <= keywords
    # plugin_version 需与 package.v3.json 同步
    package = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"))["IkuaiAssistant"]
    assert package["version"] == "2.1.7"
