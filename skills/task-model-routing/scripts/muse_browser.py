"""Wake an isolated Muse browser and report its safe MCP readiness status."""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import threading
import time
import tomllib
from urllib.parse import urlsplit

from review_settings import load_router
from team_runtime import state_dir


MUSE_URL = "https://muse.ai/"
SETTINGS_FILE = "muse-browser-settings.json"
DEFAULT_SETTINGS = {"port": 9222, "browser": "default"}
SAFE_SCRIPT = "workbuddy-muse-safe.mjs"
VENDORED = Path(__file__).resolve().parents[3] / "plugins/coding-hub/integrations/muse-browser"
PROG_ID_KEY = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
BROWSERS = {
    "chrome": ("chrome.exe", Path("Google/Chrome/Application/chrome.exe")),
    "edge": ("msedge.exe", Path("Microsoft/Edge/Application/msedge.exe")),
}
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
STATUS_FIELDS = ("browserRunning", "loggedIn", "composerReady", "headless")
WAKE_LOCK = threading.Lock()
STARTING: dict[tuple[Path, int], float] = {}


def _valid_port(value):
    return type(value) is int and 1024 <= value <= 65535


def validate(payload, *, console_port=None):
    if not isinstance(payload, dict) or payload.keys() != {"port", "browser"}:
        raise ValueError("Muse 浏览器设置须包含 port 和 browser。")
    port = payload["port"]
    browser = payload["browser"]
    if not _valid_port(port) or port == console_port:
        raise ValueError("调试端口须为 1024 到 65535 的整数，且与控制台端口不同。")
    if browser not in ("default", "chrome", "edge"):
        raise ValueError("浏览器须为 default、chrome 或 edge。")
    return {"port": port, "browser": browser}


def read(root):
    try:
        with (root / SETTINGS_FILE).open("rb") as stream:
            data = stream.read(4097)
        if len(data) > 4096:
            raise ValueError("设置文件超限")
        return validate(json.loads(data)), None
    except FileNotFoundError:
        return DEFAULT_SETTINGS.copy(), None
    except (OSError, ValueError, RecursionError):
        return DEFAULT_SETTINGS.copy(), "Muse 浏览器设置文件无效或不可读，请重新保存。"


def save(root, payload, *, console_port):
    settings = validate(payload, console_port=console_port)
    load_router().atomic_write_text(root / SETTINGS_FILE, json.dumps(settings) + "\n")
    return settings


def cdp_url(port):
    return f"http://127.0.0.1:{port}"


def routed_environment():
    settings, error = read(state_dir())
    if error:
        raise load_router().RouterError(error)
    return {**os.environ, "MUSE_CDP": cdp_url(settings["port"])}


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def configured_bridge():
    """Return only the local configured command candidate and parsed loopback port."""
    try:
        config = load_router().find_default_config()
        data = tomllib.loads(config.read_text(encoding="utf-8"))
        section = _as_dict(_as_dict(data.get("mcp_servers")).get("muse-browser-safe"))
        raw_url = _as_dict(section.get("env")).get("MUSE_CDP", "")
        url = urlsplit(raw_url if isinstance(raw_url, str) else "")
        port = url.port
        if (url.scheme != "http" or url.hostname not in LOOPBACK or not _valid_port(port)
                or url.username is not None or url.password is not None or url.path not in ("", "/")
                or url.query or url.fragment):
            port = None
        args = section.get("args")
        if not isinstance(args, list) or len(args) != 1 or not isinstance(args[0], str):
            return None, None, port
        script = Path(args[0])
        node = section.get("command")
        if not isinstance(node, str) or Path(node).name.casefold() not in {"node", "node.exe"}:
            node = None
        return script, node, port
    except (OSError, ValueError, TypeError, RecursionError):
        return None, None, None


def is_safe_bridge(script):
    return (script.is_absolute() and script.name.casefold() == SAFE_SCRIPT
            and script.is_file() and (script.parent / "muse-driver.mjs").is_file())


def bridge_command(configured_script, configured_node):
    node = configured_node or shutil.which("node")
    if node is None:
        return None
    node_path = Path(node)
    if not node_path.is_absolute():
        node = shutil.which(node)
    elif not node_path.is_file():
        node = shutil.which("node")
    if node is None:
        return None
    vendored = VENDORED / SAFE_SCRIPT
    if is_safe_bridge(vendored) and all((VENDORED / "node_modules" / dep).is_dir()
                                       for dep in ("@modelcontextprotocol/sdk", "playwright-core", "zod")):
        return [node, str(vendored)]
    if configured_script is not None and is_safe_bridge(configured_script):
        return [node, str(configured_script)]
    return None


def _status(state, message, flags=None, *, running=False):
    flags = flags or {}
    result = {
        "state": state, "browserRunning": flags.get("browserRunning", running),
        "loggedIn": flags.get("loggedIn"), "composerReady": flags.get("composerReady"),
        "message": message,
    }
    if "headless" in flags:
        result["headless"] = flags["headless"]
    return result


def _cdp_json(port, path, *, limit=65536):
    # Connect directly to the loopback socket without proxying or redirects.
    # Windows loopback RST on unbound ports can take ~2.0s before raising ConnectionRefusedError.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2.6)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("not a DevTools HTTP response")
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("DevTools response exceeds size limit")
        return json.loads(data)
    finally:
        connection.close()


def _endpoint(port):
    try:
        value = _as_dict(_cdp_json(port, "/json/version"))
        browser = value.get("Browser")
        raw_url = value.get("webSocketDebuggerUrl")
        url = urlsplit(raw_url if isinstance(raw_url, str) else "")
        if (isinstance(browser, str) and browser.startswith(("Chrome/", "Edg/"))
                and url.scheme == "ws" and url.hostname in LOOPBACK and url.port == port
                and url.username is None and url.password is None
                and url.path.startswith("/devtools/browser/") and not url.query and not url.fragment):
            return "cdp"
    except ConnectionRefusedError:
        return "offline"
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        pass
    return "port_conflict"


def _bridge_status(command, port):
    router = load_router()
    client = None
    try:
        # muse-driver status() waits up to 8s for the editor locator when Muse is signed out.
        client = router.StdioMcpClient(command, cwd=Path(command[1]).parent, timeout=8,
                                       env={**os.environ, "MUSE_CDP": cdp_url(port)})
        client.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "coding-hub-muse-status", "version": "1.0.0"},
        }})
        if not isinstance(client.wait_for_response(1).get("result"), dict):
            return None
        client.send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        client.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "muse_status", "arguments": {}}})
        result = _as_dict(client.wait_for_response(2).get("result"))
        if result.get("isError") is True or not isinstance(result.get("content"), list):
            return None
        for part in result["content"]:
            text = _as_dict(part).get("text")
            if isinstance(text, str) and len(text) <= 4096:
                value = _as_dict(json.loads(text))
                if all(type(value.get(field)) is bool for field in STATUS_FIELDS):
                    return {field: value[field] for field in STATUS_FIELDS}
    except (router.RouterError, OSError, ValueError, RecursionError):
        pass
    finally:
        if client is not None:
            client.close()
    return None


def _active_status(command, port):
    flags = _bridge_status(command, port) if command else None
    if flags is None:
        return _status("bridge_unavailable", "调试端口已就绪，暂时无法从安全桥读取 Muse 状态。", running=True)
    if not flags["browserRunning"]:
        return _status("tab_missing", "调试浏览器已运行，安全桥未连接到 Muse 标签。", running=True)
    if not flags["loggedIn"]:
        return _status("sign_in_required", "请在 Muse 标签中完成登录。", flags)
    if not flags["composerReady"]:
        return _status("composer_unavailable", "已登录 Muse，输入框尚未就绪。", flags)
    return _status("ready", "Muse 已登录，输入框已就绪。", flags)


def _settings_info(root, console_port, settings=None):
    error = None
    if settings is None:
        settings, error = read(root)
    port = settings["port"]
    script, node, configured = configured_bridge()
    bridge = {"routedPort": port, "portApplied": configured == port}
    if configured is not None:
        bridge["configuredPort"] = configured
    result = {"settings": settings, "bridge": bridge}
    if error:
        status = _status("settings_invalid", error)
    elif port == console_port:
        status = _status("port_conflict", "Muse 调试端口与控制台端口冲突，请更换端口。")
    else:
        status = None
    return result, status, bridge_command(script, node)


def _starting(root, port):
    return STARTING.get((root, port), 0) > time.monotonic()


def document(root, *, console_port, settings=None):
    result, status, command = _settings_info(root, console_port, settings)
    if status is None:
        port = result["settings"]["port"]
        endpoint = _endpoint(port)
        if endpoint == "cdp":
            status = _active_status(command, port)
        elif endpoint == "port_conflict":
            status = _status(endpoint, "该端口已被占用，无法识别为 Chrome 或 Edge 调试端口。")
        elif _starting(root, port):
            status = _status("starting", "浏览器启动请求已提交，正在等待调试端口。")
        else:
            status = _status("offline", "该端口尚无 Muse 调试浏览器。")
    return {**result, "status": status}


def _read_registry(hive, key, name="", *, view=0):
    import winreg
    try:
        with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as handle:
            value, _ = winreg.QueryValueEx(handle, name)
        return os.path.expandvars(value) if isinstance(value, str) else None
    except OSError:
        return None


def _browser_executable(value, expected_name):
    if not value:
        return None
    path = Path(value.strip().strip('"'))
    if path.is_absolute() and path.name.casefold() == expected_name and path.is_file():
        return path
    return None


def _registered_command_executable(value):
    if not value:
        return None
    match = re.match(r'^\s*(?:"([^"]+\.exe)"|([^"]+?\.exe))(?=\s|$)', value, re.I)
    return (match.group(1) or match.group(2)) if match else None


def _windows_browser(choice):
    if os.name != "nt":
        return None, None
    import winreg

    browser = choice
    prog_id = None
    if choice == "default":
        prog_id = _read_registry(winreg.HKEY_CURRENT_USER, PROG_ID_KEY, "ProgId") or ""
        if re.fullmatch(r"ChromeHTML(?:[.][A-Za-z0-9._-]+)?", prog_id, re.I):
            browser = "chrome"
        elif prog_id.casefold() == "msedgehtm":
            browser = "edge"
        else:
            return None, None
    name, relative = BROWSERS[browser]
    if prog_id:
        command = _read_registry(winreg.HKEY_CLASSES_ROOT, prog_id + r"\shell\open\command")
        exe = _browser_executable(_registered_command_executable(command), name)
        if exe is not None:
            return browser, exe
    key = rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{name}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (0, winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            exe = _browser_executable(_read_registry(hive, key, view=view), name)
            if exe is not None:
                return browser, exe
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(variable)
        if base:
            exe = _browser_executable(str(Path(base) / relative), name)
            if exe is not None:
                return browser, exe
    return browser, None


def _existing_bridge_profile(browser, port):
    if browser != "chrome":
        return None
    script, _, configured = configured_bridge()
    if script is None or configured not in (None, port):
        return None
    candidate = script.parent / ".muse-profile"
    try:
        info = candidate.lstat()
    except OSError:
        return None
    if stat.S_ISDIR(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400):
        return candidate
    return None


def _profile(root, browser, port):
    existing = _existing_bridge_profile(browser, port)
    if existing is not None:
        return existing
    directory = root
    for component in ("muse-browser-profiles", browser, str(port)):
        directory /= component
        directory.mkdir(exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise OSError("Muse 浏览器 profile 目录无效")
    return directory


def _launch(root, exe, browser, port):
    profile = _profile(root, browser, port)
    return subprocess.Popen(
        [str(exe), f"--user-data-dir={profile}", f"--remote-debugging-port={port}",
         "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
         "--new-window", MUSE_URL],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        shell=False, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )


def _is_muse_page(target):
    if not isinstance(target, dict) or target.get("type") != "page":
        return False
    url = target.get("url")
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return parsed.scheme == "https" and parsed.hostname == "muse.ai"
    except ValueError:
        return False


def _open_muse_tab(port):
    targets = _cdp_json(port, "/json/list", limit=512 * 1024)
    if not isinstance(targets, list):
        raise ValueError("DevTools targets 格式无效")
    if any(_is_muse_page(target) for target in targets):
        return False
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.8)
    try:
        connection.request("PUT", f"/json/new?{MUSE_URL}")
        if connection.getresponse().status != 200:
            raise ValueError("浏览器拒绝新建 Muse 标签")
    finally:
        connection.close()
    return True


def wake(root, *, console_port):
    with WAKE_LOCK:
        result, status, command = _settings_info(root, console_port)
        if status is not None:
            return {**result, "status": status}
        port = result["settings"]["port"]
        endpoint = _endpoint(port)
        if endpoint == "port_conflict":
            status = _status(endpoint, "该端口已被占用，无法识别为 Chrome 或 Edge 调试端口。")
        elif endpoint == "cdp":
            try:
                opened = _open_muse_tab(port)
            except (OSError, ValueError, http.client.HTTPException, RecursionError):
                opened = False
            status = (_status("starting", "已打开 Muse 标签，请等待页面加载或完成登录。", running=True)
                      if opened else _active_status(command, port))
        elif _starting(root, port):
            status = _status("starting", "浏览器启动请求已提交，正在等待调试端口。")
        else:
            choice = result["settings"]["browser"]
            browser, exe = _windows_browser(choice)
            if exe is None:
                message = ("当前默认浏览器无法作为 Muse 调试浏览器，请选择 Chrome 或 Edge。"
                           if choice == "default" else "未找到所选浏览器的可用安装。")
                status = _status("unsupported_browser", message)
            else:
                try:
                    root.mkdir(parents=True, exist_ok=True)
                    _launch(root, exe, browser, port)
                    STARTING[(root, port)] = time.monotonic() + 6
                    status = _status("starting", "浏览器启动请求已提交，正在等待调试端口。")
                except (OSError, ValueError):
                    status = _status("launch_failed", "无法启动 Muse 专用调试浏览器。")
        return {**result, "status": status}
