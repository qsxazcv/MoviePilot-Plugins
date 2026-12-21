"""ikuai-cli 命令安全策略与短期预览缓存。"""
from dataclasses import dataclass
import secrets
import time
from threading import Lock


@dataclass(frozen=True)
class CommandDecision:
    """表示 CLI 命令的安全判定结果。"""
    allowed: bool
    write: bool
    high_risk: bool
    requires_preview: bool
    reason: str


class PreviewStore:
    """保存五分钟内有效的一次性写操作预览。"""
    def __init__(self, ttl: int = 300):
        self._ttl = ttl
        self._items = {}
        self._lock = Lock()

    def create(self, args: list[str]) -> str:
        """创建命令预览并返回短期 ID。"""
        now = time.monotonic()
        digest = secrets.token_urlsafe(24)
        with self._lock:
            self._prune(now)
            if len(self._items) >= 256:
                self._items.pop(next(iter(self._items)))
            self._items[digest] = (tuple(args), now + self._ttl)
        return digest

    def consume(self, preview_id: str, args: list[str]) -> tuple[bool, str]:
        """校验并一次性消费命令预览。"""
        with self._lock:
            item = self._items.pop(str(preview_id or ""), None)
            if not item:
                return False, "预览不存在或已过期"
            expected, expires = item
            if time.monotonic() > expires:
                return False, "预览不存在或已过期"
            if expected != tuple(args):
                return False, "执行命令与预览内容不一致"
            return True, ""

    def _prune(self, now: float) -> None:
        """清理过期预览。"""
        for key, (_, expires) in list(self._items.items()):
            if expires <= now:
                self._items.pop(key, None)


_DENIED = {"ok": False, "write": False, "error_type": "command_not_allowed", "error": "命令或参数未登记，禁止执行"}
# 插件已连接的路由器管理分组：全部分开放行，写操作由预览与确认闸门把关。
_ALLOWED_TOP_LEVEL = {
    "advanced", "auth-server", "log", "monitor", "network", "objects", "qos",
    "routing", "security", "system", "users", "version", "vpn", "wireless",
}
# 这些是插件本机 CLI 元命令或本地凭据操作，不是路由器管理能力。
_BLOCKED_TOP_LEVEL = {"auth", "repl", "completion", "help"}
# 整组都是只读查询的顶层命令。
_ALWAYS_READ_TOP_LEVEL = {"monitor", "version", "auth-server"}
# 命中任意一段即视为写操作，必须走 dry_run 预览与 confirm 确认。
_WRITE_ACTION_PARTS = {
    "create", "update", "delete", "remove", "toggle", "set", "clear", "kick",
    "start", "stop", "restart", "upgrade", "backup", "restore", "sync", "reset",
    "apply", "save", "import", "add", "del", "enable", "disable",
}
# 名字里带写操作词、但实际是只读查询的例外路径。
_READ_ONLY_PATHS = {
    ("system", "upgrade", "check"),
    ("system", "upgrade", "get"),
    ("system", "upgrade", "status"),
    ("system", "backup", "list"),
    ("system", "backup-auto", "get"),
}
_MAX_ARGS = 200
_MAX_ARG_LENGTH = 4096


def _command_words(args: list[str]) -> list[str]:
    """截取首个选项之前的位置参数，用于识别命令路径与写操作关键字。"""
    words: list[str] = []
    for token in args[1:]:
        if token.startswith("-"):
            break
        words.append(token)
    return words


def check_command(args: list[str]) -> dict:
    """放开全部路由管理命令；写操作按关键字识别后交由预览与确认环节把关。"""
    if not args or len(args) > _MAX_ARGS or any(len(arg) > _MAX_ARG_LENGTH for arg in args):
        return _DENIED
    if any("\x00" in arg for arg in args):
        return _DENIED
    top = args[0]
    if top in _BLOCKED_TOP_LEVEL:
        return {
            "ok": False,
            "write": False,
            "error_type": "command_not_allowed",
            "error": f"不允许通过插件执行 {top} 命令",
        }
    if top not in _ALLOWED_TOP_LEVEL:
        return _DENIED
    if top in _ALWAYS_READ_TOP_LEVEL:
        return {"ok": True, "write": False}
    words = _command_words(args)
    if not words:
        return _DENIED
    if (top, *words[:2]) in _READ_ONLY_PATHS:
        return {"ok": True, "write": False}
    parts = {part for word in words for part in word.lower().split("-")}
    return {"ok": True, "write": bool(parts & _WRITE_ACTION_PARTS)}
