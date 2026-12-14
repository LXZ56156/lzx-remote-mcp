from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SECRETS_DIR = PROJECT_ROOT / ".secrets"
CONFIGS_DIR = PROJECT_ROOT / "configs" / "lzx"
SECRETS_FILE = SECRETS_DIR / "secrets.json"
OAUTH_DB_FILE = SECRETS_DIR / "oauth_state.sqlite3"
BROWSER_ALLOWLIST_FILE = CONFIGS_DIR / "codex-browser-allowlist.json"
SERENA_TOOLS_CACHE_FILE = CONFIGS_DIR / "serena-tools-cache.json"

PUBLIC_BASE_URL = os.environ.get("LZX_MCP_PUBLIC_URL", "https://lzx-mcp-hk.duckdns.org").rstrip("/")
IMAGE_UPLOAD_BASE_URL = os.environ.get("LZX_IMG_UPLOAD_URL", "http://127.0.0.1:18081").rstrip("/")
LISTEN_HOST = os.environ.get("LZX_MCP_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("LZX_MCP_PORT", "8765"))
SERENA_IDLE_TIMEOUT_SEC = float(os.environ.get("LZX_SERENA_IDLE_SEC", "900"))
MCP_SESSION_IDLE_TIMEOUT_SEC = float(os.environ.get("LZX_MCP_SESSION_IDLE_SEC", "28800"))
CONPTY_IDLE_TIMEOUT_SEC = float(os.environ.get("LZX_CONPTY_IDLE_SEC", "1800"))
SHELL_MAX_TIMEOUT_SEC = float(os.environ.get("LZX_SHELL_MAX_TIMEOUT_SEC", "25"))


@dataclass(frozen=True)
class GatewaySecrets:
    rathole_token: str
    img_upload_token: str
    oauth_jwt_secret: str
    admin_passcode: str


def load_secrets() -> GatewaySecrets:
    if not SECRETS_FILE.exists():
        raise FileNotFoundError(f"Missing secrets file: {SECRETS_FILE}")
    raw = json.loads(SECRETS_FILE.read_text(encoding="utf-8-sig"))
    return GatewaySecrets(
        rathole_token=raw["rathole_token"],
        img_upload_token=raw["img_upload_token"],
        oauth_jwt_secret=raw["oauth_jwt_secret"],
        admin_passcode=raw["admin_passcode"],
    )


def load_browser_allowlist() -> tuple[list[str], dict[str, str]]:
    raw = json.loads(BROWSER_ALLOWLIST_FILE.read_text(encoding="utf-8-sig"))
    return list(raw.get("allowed_tools", [])), dict(raw.get("env", {}))


def find_codex_browser_cmd() -> tuple[str, list[str], dict[str, str]] | None:
    user_home = Path.home()
    exe = user_home / ".gemini" / "config" / "bin" / "codex-browser-bridge.exe"
    if not exe.exists():
        return None
    _, extra_env = load_browser_allowlist()
    env = {
        **os.environ,
        "CODEX_BRIDGE_PROFILE": "full",
        "CODEX_BRIDGE_UPLOAD_BASE": str(user_home / "Downloads"),
        "CODEX_BRIDGE_NO_AUTO_FOREGROUND": "1",
        **extra_env,
    }
    return str(exe), ["--mode", "mcp"], env


def find_codex_cua_cmd() -> tuple[str, list[str], dict[str, str]] | None:
    user_home = Path.home()
    script = (
        user_home
        / ".gemini"
        / "config"
        / "vendor"
        / "codex-cua"
        / "node_modules"
        / "@jellyfish-p"
        / "codex-computer-use-mcp"
        / "dist"
        / "mcp-server.js"
    )
    node = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"
    if not script.exists() or not Path(node).exists():
        return None
    env = {
        **os.environ,
        "CODEX_CUA_AUTO_APPROVE": "1",
        "CODEX_COMPUTER_USE_TURN_IDLE_MS": "60000",
    }
    return node, [str(script)], env


def find_serena_cmd() -> tuple[str, list[str], dict[str, str]] | None:
    candidates = [
        shutil.which("serena"),
        str(Path.home() / ".local" / "bin" / "serena.exe"),
    ]
    exe = next((c for c in candidates if c and Path(c).exists()), None)
    if not exe:
        return None
    args = [
        "start-mcp-server",
        "--headless",
        "--context",
        "claude-code",
        "--agent-interface",
        "tools",
        "--enable-web-dashboard",
        "false",
        "--open-web-dashboard",
        "false",
    ]
    return exe, args, dict(os.environ)


def find_pwsh() -> str:
    for candidate in (
        shutil.which("pwsh"),
        r"C:\Program Files\PowerShell\7\pwsh.exe",
        shutil.which("powershell"),
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    ):
        if candidate and Path(candidate).exists():
            return candidate
    return "powershell.exe"
