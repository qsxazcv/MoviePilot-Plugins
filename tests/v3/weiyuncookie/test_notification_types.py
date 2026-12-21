import ast
import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "weiyuncookie"
SOURCE = (PLUGIN_DIR / "__init__.py").read_text(encoding="utf-8")

EXPECTED_TYPES = {
    "login_qrcode",
    "login_busy",
    "login_summary",
    "login_failed",
    "cookie_check",
    "cookie_status",
    "cookie_invalid",
    "openlist_sync_success",
    "openlist_sync_failed",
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


def test_notification_types_are_declared_with_valid_samples():
    specs = _literal_specs()
    assert len(specs) == 9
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


def test_every_notification_call_passes_notice_type_and_template_vars():
    tree = ast.parse(SOURCE)
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "__post_mp_notification"
    ]
    # 定义处没有调用，9 个通知调用点各需传入 notice_type 与 template_vars。
    cases = [
        call for call in calls
        if any(kw.arg == "notice_type" for kw in call.keywords)
    ]
    assert len(cases) == 9
    for call in cases:
        args = {kw.arg: kw.value for kw in call.keywords}
        assert "notice_type" in args and isinstance(args["notice_type"], ast.Constant)
        assert args["notice_type"].value in EXPECTED_TYPES
        assert "template_vars" in args and isinstance(args["template_vars"], ast.Dict)


def test_post_message_forwards_notice_contract():
    tree = ast.parse(SOURCE)
    method = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "__post_mp_notification"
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
    package = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"))["weiyuncookie"]
    assert package["version"] == "1.2.12"


def test_qrcode_splits_rich_card_and_native_image():
    tree = ast.parse(SOURCE)
    method = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "__notify_qrcode"
    )
    notice_calls = [
        node for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "__post_mp_notification"
    ]
    # 文字提醒不带附件，才能进入宿主插件通知模板渲染。
    assert len(notice_calls) == 1
    notice_keywords = {kw.arg for kw in notice_calls[0].keywords}
    assert not ({"image", "file_path"} & notice_keywords)
    assert "notice_type" in notice_keywords
    # 二维码地址只通过 link 字段交给渠道追加，正文不再重复拼一遍。
    assert "如果图片无法显示" not in SOURCE

    image_method = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "__post_qrcode_image"
    )
    image_calls = [
        node for node in ast.walk(image_method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "post_message"
    ]
    # 二维码原图单独上传：native_image，且不传 notice_type（避免被模板整条吃掉附件）。
    assert len(image_calls) == 1
    image_keywords = {kw.arg for kw in image_calls[0].keywords}
    assert {"image", "native_image"} <= image_keywords
    assert "notice_type" not in image_keywords
    # 不带 title/text：图片消息只发纯图，避免渠道再多发一条重复说明气泡。
    assert not ({"title", "text"} & image_keywords)
