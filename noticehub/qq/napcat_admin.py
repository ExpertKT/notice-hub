"""NapCat discovery and one-click OneBot wiring."""
from __future__ import annotations

import json
import datetime
import hashlib
import logging
import os
import re
import socket
import subprocess
import urllib.error
import urllib.parse
import sys
import shutil
import tempfile
import threading
import time
import zipfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from noticehub.platform import ttl_cache
from noticehub.platform.config import RUNTIME_ROOT
from noticehub.qq.messages import NAPCAT_DIR_HINT, QQ_NOT_FOUND_GUIDE
from noticehub.floatball.win_text import decode_console_output

# 上游 NapNeko/NapCatQQ 在 2026-11-12 删光了 release 与 tag，仓库只剩一个写着 "Ending" 的 README，
# napneko.github.io 也已 404 —— 钉死的下载地址夜里就变成了 404。
# 现在指向社区留档 XingYunStar/NapCatQQ 的同名资产：它不是我们控制的源，所以只有命中
# NAPCAT_KNOWN_SHA256 里那一条指纹才装得下去，留档被换人会直接校验失败而不是装上野包。
NAPCAT_DOWNLOAD_URL = "https://github.com/XingYunStar/NapCatQQ/releases"
# The OneKey zip is only a 994 KB installer stub. Install the actual shell payload.
NAPCAT_SHELL_ZIP_URL = "https://github.com/XingYunStar/NapCatQQ/releases/download/v4.18.42/NapCat.Shell.zip"
_QQ_REQUIRED_ERROR = QQ_NOT_FOUND_GUIDE
# 一键接入要一句最短的「为什么装不了」，后面再补完整指引（QQ_NOT_FOUND_GUIDE 里有下载地址与三步）。
_QQ_REQUIRED_SHORT = "没找到官方 QQ（NapCat 是挂在 QQ 上的引擎，要先装 QQ NT）。"
_QQ_ENV_KEY = "NOTICEHUB_QQ_EXE"
_LEGACY_QQ_ENV_KEY = "QQ_DIGEST_QQ_EXE"
_QQ_SCAN_DEPTH = 3
_QQ_SCAN_SKIP = frozenset({"node_modules", "windowsapps", "$recycle.bin"})
_LAST_INSTALL_ROOT: Path | None = None
NAPCAT_VERSION = "v4.18.42"
# NapCat 安装包已知 SHA-256：{版本号或文件名: 64 位 hex}。
# 下载回来的包会被直接解压执行，只查 4 字节魔数挡不住被替换过的包。
# 表里查不到该包 = **拒绝自动安装**（fail-closed），绝不是「空表就跳过校验」。
# 现在这一条是从留档镜像取下来、解出 napcat.mjs 里写着 4.18.42 之后算的：
# 上游已停更，没人再对同名资产做担保，指纹是这里唯一的担保。
NAPCAT_KNOWN_SHA256: dict[str, str] = {
    "v4.18.42": "02e5ff0f79916c1e04c81c1b4590056406fb4293f1f1300c955e71fd08b2829d",
}
MAX_EXTRACTED_BYTES = 800 * 1024 * 1024
MAX_EXTRACTED_ENTRIES = 5000

# ------------------------------------------------------------------ 探针（进程/端口）
# 这台机器上起一次 PowerShell 要 3 秒上下（CIM 全表查询更久），而 /api/napcat/status
# 每被轮询一次就要问好几遍「谁在跑」。所以：子进程一律带超时，结果进 8 秒 TTL 缓存，
# 能不起 PowerShell 就不起（进程名与 PID 用 tasklist，命令行才真去查 CIM）。
PROBE_TIMEOUT = 10.0
PROBE_CACHE_SECONDS = 10.0

# 拉起 NapCat 之后等这么久再判断它活没活：启动器自己会常驻（拉起的 QQ 是它的子进程），
# 立刻退出就说明没真起来——旧 QQ 进程占着同一个数据目录，或加载器被安全软件拦了。
_LAUNCH_LIVENESS_SECONDS = 3.0

# 「帮我连上它」：先试 3001、3000，再试引擎配置里声明的端口；整段 3 秒内结束。
DEFAULT_API_PORTS = (3001, 3000)
API_PROBE_SECONDS = 0.6
DISCOVER_BUDGET_SECONDS = 3.0
PROBE_READ_LIMIT = 64 * 1024
CANDIDATES_CACHE_SECONDS = 30.0
_CACHE_CANDIDATES = "napcat:api-candidates"
_CACHE_TASKLIST = "napcat:tasklist"
_CACHE_DETAILS = "napcat:process-details"
_CACHE_PORTS = "napcat:ports"
# 只读的目录探测也要缓存：本机连 stat 一次都要 0.35 秒（杀毒在扫），
# status 一次请求要问「引擎在哪、二维码在哪」好几遍，串起来就是 1 秒多。
_CACHE_ROOTS = "napcat:roots"
_CACHE_BOOT = "napcat:boot"
_CACHE_QR = "napcat:qr-file"
ROOTS_CACHE_SECONDS = 5.0
BOOT_CACHE_SECONDS = 5.0
QR_CACHE_SECONDS = 2.0
_NAPCAT_BOOT_EXE = "NapCatWinBootMain.exe"

LOGGER = logging.getLogger(__name__)


class InstallRejected(Exception):
    """安装包完整性校验拒绝：文案原样回给用户，不加「安装失败」前缀。"""


def _run_probe(args: list[str], *, what: str) -> bytes | None:
    """起一个只读探针子进程。超时/失败只记 warning 并返回 None（按「查不到」处理）。"""
    try:
        return subprocess.check_output(
            args,
            stderr=subprocess.DEVNULL,
            timeout=PROBE_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
    except subprocess.TimeoutExpired:
        LOGGER.warning("查询%s超过 %.0f 秒，本次按「查不到」处理", what, PROBE_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        LOGGER.warning("查询%s失败（%s），本次按「查不到」处理", what, error)
    return None


def _tasklist_rows() -> list[dict[str, str]]:
    """进程名 / PID 表，走 tasklist（比 PowerShell 快一个数量级），8 秒缓存。"""

    def produce() -> list[dict[str, str]]:
        raw = _run_probe(["tasklist.exe", "/FO", "CSV", "/NH"], what="进程列表")
        if raw is None:
            return []
        rows: list[dict[str, str]] = []
        for line in decode_console_output(raw).splitlines():
            parts = [item.strip().strip('"') for item in line.split('","')]
            if len(parts) < 2:
                continue
            name, pid = parts[0].strip('"'), parts[1].strip('"')
            if name and pid.isdigit():
                rows.append({"name": name, "pid": pid})
        return rows

    return ttl_cache.get(_CACHE_TASKLIST, PROBE_CACHE_SECONDS, produce, cache_empty=False)


def _process_details() -> list[dict[str, Any]]:
    """进程全表（名字 / PID / 命令行 / 可执行路径）。只在真要命令行时才查，8 秒缓存。"""

    def produce() -> list[dict[str, Any]]:
        script = (
            "Get-CimInstance Win32_Process | "
            "Select-Object Name,ProcessId,ParentProcessId,CreationDate,CommandLine,ExecutablePath | ConvertTo-Json -Compress"
        )
        raw = _run_probe(["powershell.exe", "-NoProfile", "-Command", script], what="进程命令行")
        if raw is None:
            return []
        try:
            data = json.loads(decode_console_output(raw) or "[]")
        except json.JSONDecodeError:
            LOGGER.warning("进程表解析失败，本次按「查不到」处理")
            return []
        if isinstance(data, dict):
            data = [data]
        return [row for row in data if isinstance(row, dict)]

    return ttl_cache.get(_CACHE_DETAILS, PROBE_CACHE_SECONDS, produce, cache_empty=False)


def clear_probe_cache() -> None:
    """安装/启动/重启/停止之后主动失效：不许让用户看到缓存里的旧状态。"""
    for key in (_CACHE_TASKLIST, _CACHE_DETAILS, _CACHE_PORTS, _CACHE_ROOTS, _CACHE_BOOT, _CACHE_QR, _CACHE_CANDIDATES):
        ttl_cache.clear(key)


def _named_pids(name: str) -> list[int]:
    target = name.casefold()
    return [int(row["pid"]) for row in _tasklist_rows() if row["name"].casefold() == target]


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _expected_package_sha256(archive_name: str, version: str, data_dir: Any = None) -> str:
    # 优先本机登记（首次安装时用户点确认后写入），其次代码内置表。
    # 内置表为空是常态：我们无法凭空知道官方每个版本的哈希。
    local = _local_sha256_map(data_dir)
    for key in (version, archive_name):
        value = str(local.get(key) or "").strip().lower()
        if value:
            return value
    for key in (version, archive_name):
        value = str(NAPCAT_KNOWN_SHA256.get(key) or "").strip().lower()
        if value:
            return value
    return ""


def _local_sha256_path(data_dir: Any = None) -> Path | None:
    if not data_dir:
        return None
    try:
        base = Path(str(data_dir)).expanduser()
    except (TypeError, ValueError):
        return None
    if not base.is_absolute():
        return None
    return base / "napcat-sha256.json"


def _local_sha256_map(data_dir: Any = None) -> dict[str, str]:
    path = _local_sha256_path(data_dir)
    if path is None:
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {str(key): str(item) for key, item in value.items() if str(item or "").strip()}


def _remember_package_sha256(data_dir: Any, version: str, archive_name: str, digest: str) -> None:
    # 只记版本号这一条：压缩包文件名可能随下载地址变动。
    path = _local_sha256_path(data_dir)
    if path is None:
        raise ValueError("data_dir 无效，无法登记安装包哈希")
    store = _local_sha256_map(data_dir)
    store[str(version)] = digest
    if archive_name:
        store[str(archive_name)] = digest
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(store, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


@dataclass
class NapcatRoot:
    root: Path
    webui_port: int
    webui_token: str
    uins: list[str]
    live: bool


def _json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _ports_text() -> str:
    """netstat 原始输出；失败给空串（也缓存，避免每次轮询都去等它）。"""
    raw = _run_probe(["netstat", "-ano"], what="监听端口")
    return "" if raw is None else decode_console_output(raw)


def _ports(text: str | None = None) -> set[int]:
    if text is None:
        # Take bytes and decode ourselves: netstat writes GBK on Chinese Windows, and
        # text=True would decode as UTF-8 whenever UTF-8 mode is on (PYTHONUTF8=1),
        # raising UnicodeDecodeError and breaking NapCat install/start. See win_text.py.
        text = ttl_cache.get(_CACHE_PORTS, PROBE_CACHE_SECONDS, _ports_text, cache_empty=False)
    ports: set[int] = set()
    for line in text.splitlines():
        if "LISTENING" not in line.upper():
            continue
        match = re.search(r"(?:\[::\]|[^\s:]+):(\d+)\s+", line)
        if match:
            ports.add(int(match.group(1)))
    return ports


def find_roots() -> list[NapcatRoot]:
    """找已安装的 NapCat 引擎目录（5 秒缓存：一次要读注册表 + 一串目录 stat）。"""
    return ttl_cache.get(_CACHE_ROOTS, ROOTS_CACHE_SECONDS, _find_roots_uncached)


def _find_roots_uncached() -> list[NapcatRoot]:
    bases: list[Path] = []
    for raw in (os.environ.get("APPDATA", ""), os.environ.get("LOCALAPPDATA", ""), os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", "")):
        if raw:
            bases.append(Path(raw))
    env_data = os.environ.get("NOTICEHUB_DATA_DIR", os.environ.get("QQ_DIGEST_DATA_DIR", ""))
    env_napcat = os.environ.get("NOTICEHUB_NAPCAT_DIR", os.environ.get("QQ_DIGEST_NAPCAT_DIR", ""))
    if env_data:
        bases.append(Path(env_data) / "napcat")
    if env_napcat:
        bases.append(Path(env_napcat))
    qq_exe = _registry_qq_exe()
    if qq_exe is not None:
        bases.extend((qq_exe.parent, qq_exe.parent.parent))
        try:
            bases.extend(qq_exe.parent.glob("**/NapCat.*/versions/*/resources/app/napcat"))
        except OSError:
            pass

    config_roots: list[Path] = []
    seen: set[str] = set()
    for base in bases:
        if not base.is_dir():
            continue
        candidates = [base, base / "napcat"]
        try:
            packages = list(base.glob("NapCat*"))
            nested_base = base / "napcat"
            if nested_base.is_dir():
                packages.extend(nested_base.glob("NapCat*"))
        except OSError:
            packages = []
        for package in packages:
            candidates.append(package)
            try:
                for version in package.glob("versions/*"):
                    candidates.append(version / "resources" / "app" / "napcat")
            except OSError:
                pass
        for root in candidates:
            config = root / "config"
            if not root.is_dir() or not config.is_dir():
                continue
            if not any((config / name).is_file() for name in ("webui.json", "napcat.json")):
                continue
            if not (root / "NapCatWinBootMain.exe").is_file() or not (root / "NapCatWinBootHook.dll").is_file():
                continue
            key = os.path.normcase(str(root.resolve()))
            if key not in seen:
                seen.add(key)
                config_roots.append(root)

    ports = _ports() if config_roots else set()
    roots: list[NapcatRoot] = []
    for root in config_roots:
        webui = root / "config" / "webui.json"
        cfg = _json(webui) if webui.is_file() else {}
        port = int(cfg.get("port", 6099) or 6099)
        uins = sorted(p.stem.split("_", 1)[1] for p in (root / "config").glob("onebot11_*.json") if "_" in p.stem)
        roots.append(NapcatRoot(root, port, str(cfg.get("token", "")), uins, port in ports))
    return roots


def _root_mtime(root: NapcatRoot) -> float:
    try:
        files = [p for p in (root.root / "config").glob("*") if p.is_file()]
        return max((p.stat().st_mtime for p in files), default=0.0)
    except OSError:
        return 0.0


def _qr_mtime(root: NapcatRoot) -> float:
    try:
        return (root.root / "cache" / "qrcode.png").stat().st_mtime
    except OSError:
        return 0.0


def _read_body(response: Any, max_bytes: int, timeout: float) -> bytes:
    """读响应体：默认封顶 max_bytes，并给整次读取一个总时限。

    timeout 只管单次 socket 操作，read() 本身没有总时长，一个半死的本地服务慢慢滴流
    就能把调用线程拖到天荒地老（探测路径尤其明显）。所以这里按块读、自己掐 deadline，
    超时抛 TimeoutError 交给上层当失败——绝不静默返回半截或空数据。
    """
    if max_bytes <= 0:  # 显式要整包：调用点自己承担慢响应的风险
        return response.read()
    deadline = time.monotonic() + max(0.0, timeout)
    read1 = getattr(response, "read1", None)
    chunks: list[bytes] = []
    total = 0
    while total < max_bytes:
        if time.monotonic() >= deadline:
            raise TimeoutError("读响应体超时（已读 %d 字节）" % total)
        want = max_bytes - total
        chunk = read1(want) if callable(read1) else response.read(want)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _request(url: str, method: str = "GET", payload: Any = None, token: str = "", timeout: float = 3, max_bytes: int = PROBE_READ_LIMIT) -> Any:
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        raw = _read_body(response, max_bytes, timeout)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return raw


def _step(steps: list[dict[str, Any]], name: str, ok: bool, detail: str) -> None:
    steps.append({"name": name, "ok": ok, "detail": detail})


def _ports_from_url(value: Any, default: int) -> int:
    text = str(value or "")
    m = re.search(r":(\d+)(?:/|$)", text)
    return int(m.group(1)) if m else default


def _file_config(root: Path, uin: str, settings: Any) -> None:
    path = root / "config" / (f"onebot11_{uin}.json" if uin else "onebot11.json")
    if path.exists():
        try:
            cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"OneBot 配置不是有效 JSON：{path}") from exc
        if not isinstance(cfg, dict):
            raise ValueError(f"OneBot 配置必须是 JSON 对象：{path}")
        backup = path.with_name(path.name + f".bak-{time.time_ns()}")
        shutil.copy2(path, backup)
    else:
        cfg = {}
    network = cfg.setdefault("network", {})
    if not isinstance(network, dict):
        raise ValueError(f"OneBot 配置 network 必须是对象：{path}")
    network.setdefault("httpServers", [])
    network.setdefault("httpClients", [])
    network.setdefault("httpSseServers", [])
    network.setdefault("websocketServers", [])
    network.setdefault("websocketClients", [])
    network.setdefault("plugins", [])
    api_port = _ports_from_url(getattr(settings, "napcat_api_url", ""), 3001)
    server = next((x for x in network["httpServers"] if isinstance(x, dict) and x.get("port") == api_port), None)
    if server is None:
        server = {"name": "qq-notice-hub-api", "enable": True, "port": api_port, "host": "127.0.0.1", "enableCors": False, "enableWebsocket": False, "messagePostFormat": "array", "token": getattr(settings, "napcat_api_token", ""), "debug": False}
        network["httpServers"].append(server)
    else:
        server.update(enable=True, host="127.0.0.1", token=getattr(settings, "napcat_api_token", ""), messagePostFormat="array")
    url = f"http://127.0.0.1:{int(getattr(settings, 'onebot_port', 8765))}"
    client = next((x for x in network["httpClients"] if isinstance(x, dict) and x.get("url") == url), None)
    if client is None:
        network["httpClients"].append({"name": "qq-notice-hub-events", "enable": True, "url": url, "messagePostFormat": "array", "reportSelfMessage": False, "token": getattr(settings, "onebot_token", ""), "debug": False})
    else:
        client.update(enable=True, token=getattr(settings, "onebot_token", ""), messagePostFormat="array", reportSelfMessage=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        written = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"写入 OneBot 配置后校验失败：{path}") from exc
    if not isinstance(written, dict):
        raise ValueError(f"写入 OneBot 配置后不是 JSON 对象：{path}")


def _onebot_runtime_fields(root: Path, uin: str) -> str:
    """读 OneBot 配置里 NapCat 只在启动时加载的字段，用于写前/写后比对。
    文件还没建或读不出来时返回空串（视为「没有旧配置」）。
    """
    path = root / "config" / (f"onebot11_{uin}.json" if uin else "onebot11.json")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    network = cfg.get("network") if isinstance(cfg, dict) else None
    if not isinstance(network, dict):
        return ""
    server_keys = ("port", "host", "token", "messagePostFormat", "enable")
    client_keys = ("url", "token", "messagePostFormat", "reportSelfMessage", "enable")
    snapshot = {
        "httpServers": [{k: s.get(k) for k in server_keys} for s in network.get("httpServers", []) if isinstance(s, dict)],
        "httpClients": [{k: c.get(k) for k in client_keys} for c in network.get("httpClients", []) if isinstance(c, dict)],
    }
    return json.dumps(snapshot, sort_keys=True, ensure_ascii=False)


def _known_uins(engine: Path) -> list[str]:
    """引擎配置目录里出现过的 QQ 号（NapCat 按 uin 命名 OneBot 配置）。"""
    uins: list[str] = []
    for path in (engine / "config").glob("onebot11_*.json"):
        stem = path.stem
        if "_" in stem:
            uin = stem.split("_", 1)[1].strip()
            if uin:
                uins.append(uin)
    return sorted(set(uins))


def onebot_config_servers(engine: Path) -> list[dict[str, Any]]:
    """引擎目录里所有 onebot11*.json 中启用的 httpServers（用来判断配置到底有没有写进去）。"""
    servers: list[dict[str, Any]] = []
    for path in sorted((engine / "config").glob("onebot11*.json")):
        try:
            cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        network = cfg.get("network") if isinstance(cfg, dict) else None
        if not isinstance(network, dict):
            continue
        for server in network.get("httpServers") or []:
            if isinstance(server, dict) and server.get("enable"):
                servers.append({"file": path.name, "port": server.get("port"), "host": server.get("host")})
    return servers


def _int_port(value: Any) -> int:
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return 0
    return port if 0 < port < 65536 else 0


def onebot_http_ports(engine: Path | None) -> list[int]:
    """引擎配置里「已启用且有端口」的 OneBot HTTP 端口，保持文件里的顺序。

    新格式是 ``network.httpServers``；老版本写成 ``http``（单个对象或数组）。
    只读，绝不改 NapCat 的配置。
    """
    if engine is None:
        return []
    ports: list[int] = []
    for item in onebot_config_servers(engine):
        port = _int_port(item.get("port"))
        if port:
            ports.append(port)
    for path in sorted((engine / "config").glob("onebot11*.json")):
        try:
            cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(cfg, dict):
            continue
        legacy = cfg.get("http")
        entries = [legacy] if isinstance(legacy, dict) else (legacy or [])
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("enable") is False:
                continue
            port = _int_port(entry.get("port"))
            if port:
                ports.append(port)
    seen: set[int] = set()
    ordered: list[int] = []
    for port in ports:
        if port not in seen:
            seen.add(port)
            ordered.append(port)
    return ordered


def _engine_dir(settings: Any) -> Path | None:
    """本安装的引擎目录；没装就看机器上找得到的那份（用户手动起的也算）。"""
    try:
        boot = detect_boot(Path(settings.data_dir)) if settings is not None else None
    except (OSError, ValueError):
        boot = None
    if boot:
        return Path(boot["boot_exe"]).parent
    try:
        roots = find_roots()
    except (OSError, ValueError):
        roots = []
    return roots[0].root if roots else None


def api_candidates(settings: Any) -> list[str]:
    """候选 OneBot 地址：先 3001、3000，再试引擎配置里声明的端口（30 秒缓存）。

    配置端口放最后是有意的：绝大多数机器就是默认 3001；只有用户改过端口时才会多探一步。
    算一次要读注册表、递归 glob 引擎目录，登录页轮询时不能每次重算。
    """
    return ttl_cache.get(_CACHE_CANDIDATES, CANDIDATES_CACHE_SECONDS, lambda: _api_candidates_uncached(settings))


def _api_candidates_uncached(settings: Any) -> list[str]:
    ports = list(DEFAULT_API_PORTS)
    ports.extend(onebot_http_ports(_engine_dir(settings)))
    urls: list[str] = []
    for port in ports:
        url = f"http://127.0.0.1:{_int_port(port) or port}"
        if url not in urls:
            urls.append(url)
    return urls


def probe_api_url(url: str, token: str = "", timeout: float = API_PROBE_SECONDS) -> bool:
    """这个地址上有没有活的 OneBot：先连端口，再发一次 get_status。"""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 3001
    try:
        with socket.socket() as sock:
            sock.settimeout(timeout)
            if sock.connect_ex((host, port)) != 0:
                return False
    except OSError:
        return False
    try:
        # 只读 64 KB：够一个 /get_status 回包；超了就当它不是 OneBot（慢滴流的本地服务会一直喂）。
        result = _request(url.rstrip("/") + "/get_status", "GET", None, token, timeout, PROBE_READ_LIMIT)
    except Exception:  # noqa: BLE001 - 有响应但报错也算没接通
        return False
    # 收紧判据：不少本地服务都有 "status" 字段。OneBot v11 的 /get_status 一定带
    # 整数 retcode + data 对象；两个都对才算接上，免得把用户接到别的服务上。
    if not isinstance(result, dict):
        return False
    if not isinstance(result.get("retcode"), int):
        return False
    return isinstance(result.get("data"), dict)


def webui_url(settings: Any) -> str:
    """NapCat 自己的 WebUI 地址：用户要去那里开/查 OneBot HTTP 服务。"""
    engine = _engine_dir(settings)
    port = 6099
    if engine is not None:
        cfg_path = engine / "config" / "webui.json"
        cfg = _json(cfg_path) if cfg_path.is_file() else {}
        port = _int_port(cfg.get("port")) or 6099
    return f"http://127.0.0.1:{port}"


def discover_api_url(settings: Any, *, budget: float = DISCOVER_BUDGET_SECONDS) -> dict[str, Any]:
    """按候选顺序找一个真的能用的 OneBot 地址，**整段**不超过 ``budget`` 秒。

    用户手动起的那份 NapCat 端口不一定是 3001，让他自己去 WebUI 里翻端口等于没说；
    这里直接读它的配置。找不到就返回 ``ok=False`` 和试过的地址，交给界面给引导。

    预算必须是真的：候选地址的计算（读注册表 + 递归 glob）和被探测服务的慢速滴流都可能
    无限拖，所以整段跑在后台线程里，到点就带着「已经试过哪些」返回，绝不多等一秒。
    """
    deadline = time.monotonic() + max(0.0, budget)
    token = str(getattr(settings, "napcat_api_token", "") or "")
    tried: list[dict[str, Any]] = []
    found: dict[str, Any] = {"ok": False, "api_url": ""}

    def work() -> None:
        for url in api_candidates(settings):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            ok = probe_api_url(url, token, timeout=min(API_PROBE_SECONDS, remaining))
            tried.append({"url": url, "ok": ok})
            if ok:
                found["ok"] = True
                found["api_url"] = url
                return

    worker = threading.Thread(target=work, name="napcat-discover", daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        # 到点还没跑完：哪怕它紧接着探通了，这次也不能算数——预算的意义就是「到点给结论」，
        # 而不是「到点之后再看一眼它成功没成功」。
        found["ok"] = False
        found["api_url"] = ""
    if found["ok"]:
        return {"ok": True, "api_url": found["api_url"], "tried": list(tried), "error": None}
    return {
        "ok": False,
        "api_url": "",
        "tried": list(tried),
        "error": "%.0f 秒内没找到能用的 OneBot 接口（试过 %d 个地址）。"
                 "去 NapCat 的 WebUI（浏览器打开 http://127.0.0.1:6099）→ 左侧「网络配置」→ "
                 "选 OneBot 11 → 打开「HTTP 服务器」并记下端口，再回来点一次「帮我连上它」。"
                 % (budget, len(tried)),
    }


def ensure_onebot_config(settings: Any, *, engine: Path | None = None, uin: str | None = None) -> dict[str, Any]:
    """保证 NapCat 启动时读到的 OneBot 配置里真的有 HTTP 服务（3001）。

    NapCat 只在启动时读 ``config/onebot11_<uin>.json``；那个文件的 network 里没有
    httpServers，它就**根本不会开 OneBot 的 HTTP 接口**，3001 永远不会监听。而本程序
    「登录成功没有」完全靠这个接口判断 —— 于是扫码登录成功也什么都看不到，页面连一句
    反馈都给不出来（用户实测报的「扫码登录后无事发生，也没有反馈」）。

    所以任何一次启动之前都必须把配置补齐：已出现过的 uin 各写一份，加上不带 uin 的兜底，
    以及调用方明确指定的 uin。
    """
    root = Path(engine) if engine is not None else None
    if root is None:
        boot = detect_boot(Path(settings.data_dir))
        root = Path(boot["data_dir"]) if boot and boot.get("data_dir") else None
    if root is None or not root.is_dir():
        return {"ok": False, "written": [], "error": "找不到 NapCat 引擎目录"}
    targets = _known_uins(root)
    if uin and str(uin).strip() and str(uin).strip() not in targets:
        targets.append(str(uin).strip())
    targets.append("")  # 不带 uin 的兜底文件：NapCat 还没有为某个号建过配置时也得有可用的
    written: list[str] = []
    for target in dict.fromkeys(targets):
        try:
            _file_config(root, target, settings)
        except (OSError, ValueError) as exc:
            return {"ok": False, "written": written, "error": str(exc)}
        written.append("onebot11_%s.json" % target if target else "onebot11.json")
    port = _ports_from_url(getattr(settings, "napcat_api_url", ""), 3001)
    enabled = [item for item in onebot_config_servers(root) if item.get("port") == port]
    return {"ok": bool(enabled), "written": written, "port": port, "servers": enabled, "error": None if enabled else "配置里没有启用 %s 端口的 httpServer" % port}


def diagnose(settings: Any) -> dict[str, Any]:
    """把「能不能收消息」这条链拆开逐段检查，并指出第一处断点。

    以前「服务自检」只看 ``/api/napcat/status``，而那个接口本身依赖 OneBot API：
    API 起不来的原因（配置里压根没有 httpServers）它永远查不出来，用户只看到
    「扫码登录了但什么都没发生」。所以这里按链路顺序查，第一处断点就是要修的地方。
    """
    steps: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, hint: str = "") -> None:
        steps.append({"name": name, "ok": bool(ok), "detail": detail, "hint": hint})

    boot = detect_boot(Path(settings.data_dir))
    if boot is None:
        add("找到 NapCat 引擎", False, "没找到引擎目录", NAPCAT_DIR_HINT)
        return {"ok": False, "steps": steps, "broken": "找到 NapCat 引擎", "hint": steps[0]["hint"]}
    engine = Path(boot["data_dir"])
    add("找到 NapCat 引擎", True, str(engine))

    port = _ports_from_url(getattr(settings, "napcat_api_url", ""), 3001)
    servers = [item for item in onebot_config_servers(engine) if item.get("port") == port]
    if not servers:
        add("OneBot 配置里有 %s 端口的 httpServer" % port, False,
            "config/onebot11*.json 的 network.httpServers 里没有启用 %s 端口的服务" % port,
            "点「重启引擎」会自动补齐配置再启动；这之前无论怎么扫码登录都不会有反应")
        return {"ok": False, "steps": steps, "broken": "OneBot 配置里有 %s 端口的 httpServer" % port, "hint": steps[-1]["hint"]}
    add("OneBot 配置里有 %s 端口的 httpServer" % port, True, json.dumps(servers, ensure_ascii=False))

    pids = running_pids(settings)
    if not pids:
        add("本安装的 NapCat 进程在运行", False, "没有找到本安装的 NapCat 启动器进程",
            "点「启动并登录」拉起 NapCat，再用手机扫码")
        return {"ok": False, "steps": steps, "broken": "本安装的 NapCat 进程在运行", "hint": steps[-1]["hint"]}
    add("本安装的 NapCat 进程在运行", True, "pid " + ",".join(str(p) for p in pids))

    if port not in _ports():
        add("OneBot 接口端口 %s 在监听" % port, False,
            "端口没开。NapCat 要等手机扫码登录成功之后才会启动 OneBot 的 HTTP 服务",
            "用手机 QQ 扫下面的二维码；二维码一直不变就点「重启引擎」，再重新扫一次")
        return {"ok": False, "steps": steps, "broken": "OneBot 接口端口 %s 在监听" % port, "hint": steps[-1]["hint"]}
    add("OneBot 接口端口 %s 在监听" % port, True, "listening")

    return {"ok": True, "steps": steps, "broken": "", "hint": ""}


download_url = NAPCAT_DOWNLOAD_URL


def download_url() -> str:
    return NAPCAT_SHELL_ZIP_URL


_BUNDLED_PACKAGE_NAME = "NapCat.Shell.zip"


def bundled_package() -> Path | None:
    """随发行包携带的 NapCat 安装包；没有就是正常情况（回退联网下载，不报错）。

    安装根（冻结态 = exe 所在目录）下的 vendor\\NapCat.Shell.zip 优先；开发态再找仓库根。
    校验链完全复用 install()：这个函数只负责「找到文件」，不豁免任何检查。
    """
    candidates = [RUNTIME_ROOT / "vendor" / _BUNDLED_PACKAGE_NAME]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "vendor" / _BUNDLED_PACKAGE_NAME)
    if not getattr(sys, "frozen", False):
        candidates.append(Path(__file__).resolve().parents[2] / "vendor" / _BUNDLED_PACKAGE_NAME)
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _path_from_registry_value(value: Any) -> Path | None:
    text = os.path.expandvars(str(value or "")).strip()
    match = re.match(r'^"([^\"]+\.exe)"(?:,\d+)?', text, re.IGNORECASE)
    if not match:
        match = re.match(r"^(.+?\.exe)(?:,\d+)?(?:\s|$)", text, re.IGNORECASE)
    if match:
        return Path(match.group(1))
    if text:
        return Path(text) / "QQ.exe"
    return None


def _registry_qq_exe() -> Path | None:
    """Read the installed QQ NT path from known registry values, without scanning disks."""
    try:
        import winreg
    except ImportError:
        return None

    known_keys = (
        (winreg.HKEY_CURRENT_USER, r"Software\Tencent\QQNT"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Tencent\QQNT"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Tencent\QQNT"),
    )
    uninstall_keys = (
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    candidates: list[Path] = []

    def values_for(hive: Any, key_path: str) -> dict[str, Any]:
        values: dict[str, Any] = {}
        try:
            with winreg.OpenKey(hive, key_path) as key:
                index = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    values[name.casefold()] = value
                    index += 1
        except OSError:
            pass
        return values

    for hive, key_path in known_keys:
        values = values_for(hive, key_path)
        # "install" 是腾讯 QQNT 自己写的值名（HKLM\...\WOW6432Node\Tencent\QQNT 里
        # 就是 Install=D:\QQ）；漏了它会把装在非系统盘的 QQ 判成「没装」。
        for name in ("install", "installpath", "installdir", "installlocation", "path", "exepath"):
            path = _path_from_registry_value(values.get(name))
            if path is not None:
                candidates.append(path)

    for hive, root in uninstall_keys:
        try:
            with winreg.OpenKey(hive, root) as key:
                index = 0
                while True:
                    try:
                        subkey = winreg.EnumKey(key, index)
                    except OSError:
                        break
                    index += 1
                    values = values_for(hive, root + "\\" + subkey)
                    display = str(values.get("displayname", "")).casefold()
                    if "qq" not in display and "腾讯" not in display and "qq" not in subkey.casefold():
                        continue
                    for name in ("installlocation", "displayicon"):
                        path = _path_from_registry_value(values.get(name))
                        if path is not None:
                            candidates.append(path)
        except OSError:
            pass

    for path in candidates:
        if path.name.casefold() == "qq.exe" and path.is_file():
            return path.resolve()
    return None


def _running_qq_exe() -> Path | None:
    """正在运行的 QQ.exe 的完整路径；QQ 没开着或查不到时返回 None。

    先看 tasklist 有没有 QQ.exe：没有就直接 None（一次 tasklist 约 0.5 秒，而在这里起
    一次 PowerShell 要 3 秒）。真在跑才去查可执行路径。
    """
    if os.name != "nt":
        return None
    if not _named_pids("QQ.exe"):
        return None
    for row in _process_details():
        if str(row.get("Name") or "").casefold() != "qq.exe":
            continue
        text = str(row.get("ExecutablePath") or "").strip().strip('"')
        if not text:
            continue
        try:
            path = Path(text)
            if path.name.casefold() == "qq.exe" and path.is_file():
                return path.resolve()
        except OSError:
            continue
    return None


def _drive_root_qq_candidates() -> list[Path]:
    """各盘根目录下最常见的几种 QQ 安装位置（只看固定几个点，不遍历全盘）。"""
    candidates: list[Path] = []
    if os.name != "nt":
        return candidates
    for letter in "CDEFGH":
        base = Path(f"{letter}:\\")
        try:
            if not base.is_dir():
                continue
        except OSError:
            continue
        for relative in (
            ("QQ", "QQ.exe"),
            ("Tencent", "QQ", "QQ.exe"),
            ("Tencent", "QQNT", "QQ.exe"),
            ("Program Files", "Tencent", "QQNT", "QQ.exe"),
            ("Program Files (x86)", "Tencent", "QQNT", "QQ.exe"),
        ):
            candidates.append(base.joinpath(*relative))
    return candidates


def find_qq_exe(preferred_roots: tuple[Path, ...] = ()) -> Path | None:
    """Find QQ NT locally: package siblings first, then registry, then standard paths."""
    candidates: list[Path] = []
    for root in preferred_roots:
        root = Path(root)
        candidates.append(root if root.name.casefold() == "qq.exe" else root / "QQ.exe")
    env_path = os.environ.get(_QQ_ENV_KEY, os.environ.get(_LEGACY_QQ_ENV_KEY, "")).strip().strip('"')
    if env_path:
        candidates.append(Path(env_path))
    registered = _registry_qq_exe()
    if registered is not None:
        candidates.append(registered)

    program_roots = [
        os.environ.get("ProgramFiles", r"C:\\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\\Program Files (x86)"),
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("APPDATA", ""),
    ]
    for raw in program_roots:
        if not raw:
            continue
        base = Path(raw)
        candidates.extend((
            base / "Tencent" / "QQ" / "QQ.exe",
            base / "Tencent" / "QQNT" / "QQ.exe",
            base / "Programs" / "Tencent" / "QQ" / "QQ.exe",
            base / "Programs" / "Tencent" / "QQNT" / "QQ.exe",
        ))
    candidates.extend(_drive_root_qq_candidates())
    # 正在运行的 QQ 放最后：查它要先起一次 PowerShell（这台机器上约 3 秒），而前面这些
    # 候选全靠注册表 / 文件 stat。注册表命中时就没必要再等子进程。
    running = _running_qq_exe()
    if running is not None:
        candidates.append(running)
    seen: set[str] = set()
    for path in candidates:
        key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        try:
            if path.name.casefold() == "qq.exe" and path.is_file():
                return path.resolve()
        except OSError:
            continue
    return None


def _within(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        return False


def _install_step(callback: Callable[[dict[str, Any]], None] | None, name: str, detail: str) -> None:
    if callback:
        callback({"name": name, "ok": True, "detail": detail})


def _install_progress(callback: Callable[[dict[str, Any]], None] | None, /, **fields: Any) -> None:
    """把结构化进度（阶段 + 数字）交给调用方；缺的字段一律给 None，不编数字。

    webapp 用它写 job 快照，前端据此显示「已下载 x MB / 解压 n/N」。回调出错不能弄挂安装。
    """
    if callback is None:
        return
    try:
        callback({
            "stage": str(fields.get("stage") or ""),
            "downloaded_bytes": fields.get("downloaded_bytes"),
            "total_bytes": fields.get("total_bytes"),
            "extracted": fields.get("extracted"),
            "entries": fields.get("entries"),
        })
    except Exception:  # noqa: BLE001 - 进度只是观感，绝不能影响安装本身
        pass


def install(
    settings: Any,
    *,
    on_step: Callable[[dict[str, Any]], None] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    accept_sha256: str = "",
    archive_path: str | os.PathLike | None = None,
) -> dict[str, Any]:
    global _LAST_INSTALL_ROOT
    # 装完引擎的下一眼必须看到它：清掉进程/端口缓存，别让状态栏读 8 秒前的旧结果。
    clear_probe_cache()
    data_dir = Path(getattr(settings, "data_dir", "")).expanduser()
    target = (data_dir / "napcat").resolve()
    result: dict[str, Any] = {"ok": False, "installed": False, "already_installed": False, "root": None, "version": None, "bytes": 0, "error": None}
    stage_dir: Path | None = None
    old_dir: Path | None = None
    previous_root = _LAST_INSTALL_ROOT
    try:
        if not data_dir or not data_dir.is_absolute():
            raise ValueError("data_dir 必须是绝对路径")
        data_dir.mkdir(parents=True, exist_ok=True)
        existing = detect_boot(data_dir)
        if existing and Path(existing["boot_exe"]).resolve().is_relative_to(target):
            result.update(ok=True, already_installed=True, root=str(target))
            return result

        if find_qq_exe((target,)) is None:
            raise ValueError(_QQ_REQUIRED_ERROR)

        stage_dir = Path(tempfile.mkdtemp(prefix="napcat-stage-", dir=data_dir))
        archive = stage_dir / "NapCat.zip"
        # resolve() 让 payload 与下面 destination.resolve() 的物理路径口径一致：
        # 若 data_dir/TEMP 里含 8.3 短名（CI 的 RUNNER~1）或 junction/symlink 组件，
        # is_relative_to 会因「一边已解析、一边未解析」而误判越界，导致合法压缩包被拒。
        payload = (stage_dir / "payload").resolve()
        # 本地优先：发行包自带 NapCat 安装包（vendor\NapCat.Shell.zip）时直接复制，零网络请求。
        # 先用内置指纹对一次：随包文件坏了就不拿它开工，照旧联网下载，不能把用户堵死；
        # 真正的校验链（ZIP 魔数、sha256、解压限额）在下面照旧完整跑一遍，不因为是内置包少任何一步。
        from_bundle = False
        if archive_path is None:
            bundled = bundled_package()
            if bundled is not None:
                expected = _expected_package_sha256(bundled.name, NAPCAT_VERSION, data_dir)
                if expected and _file_sha256(bundled) == expected:
                    archive_path = bundled
                    from_bundle = True
                else:
                    LOGGER.warning("随包的 NapCat 安装包校验不过（%s），改用联网下载", bundled)
        _install_step(on_step, "download", "使用随包携带的 NapCat 安装包（不联网）" if from_bundle else "开始下载官方 NapCat")
        _install_progress(on_progress, stage="download", downloaded_bytes=0, total_bytes=None)
        total = 0
        if archive_path is not None:
            # 复用已经下载好、用户也确认过指纹的那份包：一键接入里「先下载算指纹、再确认安装」
            # 只需要下一次。校验（ZIP 魔数、指纹比对）下面完全照旧。
            if not from_bundle:
                _install_step(on_step, "download", "复用已下载的安装包（不重新下载）")
            shutil.copyfile(Path(archive_path), archive)
            total = archive.stat().st_size
            result["bytes"] = total
            _install_progress(on_progress, stage="verify", downloaded_bytes=total, total_bytes=total)
        else:
            with urllib.request.urlopen(download_url(), timeout=30) as response, archive.open("wb") as output:
                # 总大小只信服务端给的 Content-Length；没有就报 None，别拿估算值糊弄。
                raw_length = response.headers.get("Content-Length") if getattr(response, "headers", None) is not None else None
                try:
                    total_bytes = int(raw_length) if raw_length else None
                except (TypeError, ValueError):
                    total_bytes = None
                if total_bytes is not None and total_bytes <= 0:
                    total_bytes = None
                if total_bytes is not None:
                    _install_progress(on_progress, stage="download", downloaded_bytes=0, total_bytes=total_bytes)
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 500 * 1024 * 1024:
                        raise ValueError("下载文件超过 500 MB 上限")
                    output.write(chunk)
                    _install_step(on_step, "download", f"已下载 {total} 字节")
                    _install_progress(on_progress, stage="download", downloaded_bytes=total, total_bytes=total_bytes)
            result["bytes"] = total
            _install_progress(on_progress, stage="verify", downloaded_bytes=total, total_bytes=total)
        with archive.open("rb") as downloaded:
            if downloaded.read(4) != b"PK\x03\x04":
                raise ValueError("下载内容不是有效的压缩包（不是 ZIP 文件）")
        actual_sha = _file_sha256(archive)
        expected_sha = _expected_package_sha256(archive.name, NAPCAT_VERSION, data_dir)
        if not expected_sha:
            # 首次安装：没有登记哈希。把实算值交给用户确认（TOFU），确认就记到本机登记表；
            # 不确认就绝不继续解压——既不盲信任下载内容，也不把功能一刀切死。
            accepted = str(accept_sha256 or "").strip().lower()
            if accepted and accepted == actual_sha:
                _remember_package_sha256(data_dir, NAPCAT_VERSION, archive.name, actual_sha)
                expected_sha = actual_sha
            else:
                result["sha256"] = actual_sha
                raise InstallRejected(
                    "这一版 NapCat 还没有登记过指纹。确认要安装的话，用返回的 sha256 再提交一次：%s" % actual_sha
                )
        if actual_sha != expected_sha:
            # 包删掉（stage_dir 在 finally 里整个清理），绝不继续解压。
            try:
                archive.unlink()
            except OSError:
                pass
            raise InstallRejected("安装包校验失败（哈希不符），已丢弃")
        _install_step(on_step, "extract", "解压 NapCat")
        payload.mkdir()
        extracted = 0
        with zipfile.ZipFile(archive) as zf:
            entries = zf.infolist()
            if len(entries) > MAX_EXTRACTED_ENTRIES:
                raise InstallRejected("压缩包条目过多（%d > %d），已中止" % (len(entries), MAX_EXTRACTED_ENTRIES))
            entry_total = len(entries)
            done_entries = 0
            _install_progress(on_progress, stage="extract", extracted=0, entries=entry_total)
            for info in entries:
                name = info.filename.replace("\\", "/")
                path = Path(name)
                if path.is_absolute() or ".." in path.parts:
                    raise ValueError("压缩包包含不安全路径")
                destination = (payload / path).resolve()
                if not destination.is_relative_to(payload):
                    raise ValueError("压缩包路径越界")
                if info.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                    done_entries += 1
                    _install_progress(on_progress, stage="extract", extracted=done_entries, entries=entry_total)
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                # 边解边累计真实字节数：不信任 zip 头里的 file_size。
                with zf.open(info) as source, destination.open("wb") as handle:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        extracted += len(chunk)
                        if extracted > MAX_EXTRACTED_BYTES:
                            raise InstallRejected(
                                "解压后体积超过 %d MB 上限，已中止并清理"
                                % (MAX_EXTRACTED_BYTES // (1024 * 1024))
                            )
                        handle.write(chunk)
                done_entries += 1
                _install_progress(on_progress, stage="extract", extracted=done_entries, entries=entry_total)

        _install_progress(on_progress, stage="install")
        _LAST_INSTALL_ROOT = payload
        # 刚解压完：目录探测缓存里还是「没引擎」，必须清掉再验，否则会把刚装好的判成失败。
        clear_probe_cache()
        boot = detect_boot(data_dir)
        if not boot or not Path(boot["boot_exe"]).resolve().is_relative_to(payload):
            raise ValueError("解压完成但未找到有效 NapCat 启动文件")

        if target.exists():
            old_dir = data_dir / f"napcat-old-{time.time_ns()}"
            target.replace(old_dir)
        try:
            payload.replace(target)
        except Exception:
            if old_dir is not None and not target.exists():
                old_dir.replace(target)
            raise
        _LAST_INSTALL_ROOT = target
        result.update(ok=True, installed=True, root=str(target), version=NAPCAT_VERSION)
        if old_dir is not None:
            shutil.rmtree(old_dir, ignore_errors=True)
        _install_progress(on_progress, stage="complete")
        _install_step(on_step, "complete", "NapCat 安装完成")
    except InstallRejected as exc:
        _LAST_INSTALL_ROOT = previous_root
        result["error"] = str(exc)
    except Exception as exc:
        if old_dir is not None and old_dir.exists() and not target.exists():
            try:
                old_dir.replace(target)
            except OSError:
                pass
        _LAST_INSTALL_ROOT = previous_root
        result["error"] = f"NapCat 安装失败：{exc}"
    finally:
        if stage_dir is not None:
            try:
                shutil.rmtree(stage_dir, ignore_errors=True)
            except OSError:
                pass
    return result


def detect_boot(data_dir: Path | None = None) -> dict[str, str] | None:
    """找出本安装该用哪套引擎（5 秒缓存：内部要翻目录树 + 读配置）。"""
    return ttl_cache.get(_CACHE_BOOT, BOOT_CACHE_SECONDS, lambda: _detect_boot_uncached(data_dir))


def _detect_boot_uncached(data_dir: Path | None = None) -> dict[str, str] | None:
    roots = find_roots()
    env_data = os.environ.get("NOTICEHUB_DATA_DIR", os.environ.get("QQ_DIGEST_DATA_DIR", ""))
    env_napcat = os.environ.get("NOTICEHUB_NAPCAT_DIR", os.environ.get("QQ_DIGEST_NAPCAT_DIR", ""))
    managed_roots: list[Path | None] = [_LAST_INSTALL_ROOT]
    if data_dir is not None:
        managed_roots.append(Path(data_dir).expanduser() / "napcat")
    elif env_data:
        managed_roots.append(Path(env_data).expanduser() / "napcat")
    if env_napcat:
        managed_roots.append(Path(env_napcat).expanduser())

    bases = [root for root in managed_roots if root is not None]
    bases.extend(root.root for root in roots)
    boots: list[Path] = []
    seen: set[str] = set()
    for base in bases:
        if not base.is_dir():
            continue
        candidates = [base / "NapCatWinBootMain.exe", base / "napcat" / "NapCatWinBootMain.exe"]
        packages = [base, base / "napcat"]
        try:
            packages.extend(base.glob("NapCat*"))
            nested = base / "napcat"
            if nested.is_dir():
                packages.extend(nested.glob("NapCat*"))
        except OSError:
            pass
        for package in packages:
            if not package.is_dir():
                continue
            try:
                for version in package.glob("versions/*"):
                    candidates.append(version / "resources" / "app" / "napcat" / "NapCatWinBootMain.exe")
            except OSError:
                pass
        for boot in candidates:
            if boot.is_file():
                key = os.path.normcase(str(boot.resolve()))
                if key not in seen:
                    seen.add(key)
                    boots.append(boot)

    for boot in boots:
        hook = boot.with_name("NapCatWinBootHook.dll")
        if not hook.is_file():
            continue
        shell_dir = boot.parent
        qq = find_qq_exe((shell_dir, *boot.parents))
        if qq is None:
            continue
        patch = shell_dir / "qqnt.json"
        if patch.is_file() and _json(patch).get("isPureShell") is False:
            continue

        managed = next((root for root in managed_roots if root is not None and _within(boot, root)), None)
        config_root = next((parent for parent in (shell_dir, *boot.parents) if (parent / "config").is_dir()), boot.parent)
        if managed is not None:
            data = next((root.root for root in roots if root.root.resolve() == config_root.resolve()), config_root)
        else:
            data = next((root.root for root in roots if root.root.resolve() == shell_dir.resolve()), None)
            if data is None:
                data = max(roots, key=lambda root: (_qr_mtime(root), _root_mtime(root))).root if roots else boot.parent
        return {"boot_exe": str(boot.resolve()), "qq_exe": str(qq), "hook_dll": str(hook.resolve()), "data_dir": str(data.resolve())}
    return None


def _ensure_qq_loader(shell_dir: Path, qq_exe: Path) -> str | None:
    """把 qqnt.json 指定的加载器复制进 QQ 的 resources\\app\\；不需要处理时返回 None。

    NapCatWinBootHook.dll 会把 qqnt.json 的 main（./loadNapCat.js）当成 QQ 的主入口，
    于是 Electron 去 <QQ>\\versions\\<版本>\\resources\\app\\loadNapCat.js 找它；文件不在就弹
    「Uncaught Exception: Cannot find module ...loadNapCat.js」，QQ 起不来（用户 2026-10-11 撞上）。
    引擎目录里那份是给人看的，QQ 只认自己目录里的那份。
    """
    patch = shell_dir / "qqnt.json"
    if not patch.is_file():
        return None
    relative = Path(str(_json(patch).get("main") or ""))
    if not relative.name or relative.is_absolute() or ".." in relative.parts:
        return None
    source = shell_dir / relative
    if not source.is_file():
        return None
    qq_dir = qq_exe.parent
    apps = [app for app in (qq_dir / "resources" / "app", *sorted((qq_dir / "versions").glob("*/resources/app"))) if app.is_dir() and not (app / relative).is_file()]
    for app in apps:
        target = app / relative
        # 先写临时文件再原子改名：copy2 中途失败会留下半截文件，而上面的 apps 过滤只判断
        # 「文件在不在」，下次启动就会跳过它，让 QQ 去加载一个损坏的入口。
        staging = target.with_name(target.name + ".nh-part")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, staging)
            os.replace(staging, target)
        except OSError as exc:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass
            return f"无法把 {relative.name} 复制到 QQ 目录（{target}）：{exc}。请退出后用管理员身份运行一次，或手动把 {source} 复制过去。"
    return None


def _onebot_config_failure(detail: Any, *, stopped: bool = False) -> str:
    state = "旧的 NapCat 已经停了，新的没有起来。" if stopped else "NapCat 还没有启动。"
    return f"引擎配置没写成功：{detail or '未知原因'}。{state}看下 NapCat 目录权限和 .env 里的 NOTICEHUB_NAPCAT_DIR 对不对，再点「启动并登录」或「重启引擎」。"


def launch(settings: Any, *, uin: str | None = None, profile_dir: str | None = None) -> dict[str, Any]:
    # 动作之后状态必须立刻变真实：先把进程/端口缓存清掉，别让用户看到 8 秒前的旧按钮。
    clear_probe_cache()
    boot = detect_boot(Path(settings.data_dir))
    profile = _profile_dir(settings, profile_dir)
    result = {"ok": False, "already_running": False, "pid": None, "command": [], "profile_dir": str(profile), "boot": boot, "error": None}
    # 只认 OneBot HTTP API 端口，且必须跟 .env 里的 NOTICEHUB_NAPCAT_API_URL 走：写死 3001
    # 的话，用户改过端口就会误判「已在运行」而拒绝启动（本文件别处都按配置读）。
    # 6099 是 QQNT 自带 WebUI 的端口，用户开着日常 QQ 也会占用它；把它算进去会把
    # 「QQ 在跑」误判成「NapCat 在跑」，页面上一边说已经在运行、一边又说连不上 API。
    if _ports_from_url(getattr(settings, "napcat_api_url", ""), 3001) in _ports():
        # 端口在监听 ≠ 这个端口上是我们的 NapCat。用户常见的是别的程序占着这个端口，
        # 或者 NapCat 起了但 token 跟 .env 里写的不一样——以前这里直接报「已在运行」，
        # 页面就卡在「正在确认接口和登录状态」永远不动，二维码也不出来。
        # 所以补一次短探测：接口真应答才算已在运行；不应答就报失败并说清下一步。
        api_url = str(getattr(settings, "napcat_api_url", "") or "")
        if api_url and probe_api_url(api_url, str(getattr(settings, "napcat_api_token", "") or "")):
            result.update(ok=True, already_running=True)
            return result
        result["error"] = (
            "端口被占用但 OneBot 接口不应答：多半是 token 不一致，检查 .env 里的 token 与 NapCat 那边是否一样。"
            "改完点「重启引擎」再来一次；如果确认不是本安装的 NapCat，先把占着这个端口的程序关掉。"
        )
        return result
    # 端口没起来 ≠ 没在运行：NapCat 的 OneBot 端口要等手机扫码登录成功之后才监听，
    # 「等扫码」可能持续好几分钟。以前只按端口判断，于是这段等待期里每点一次「启动并登录」
    # 就再拉一套 NapCat + QQ；两套实例抢同一个 --user-data-dir，谁都登不进去、端口永远不开，
    # 表现就是「二维码不刷新、点了也没反应」。这里再按进程兜一次：同一个 profile 已经有
    # 启动器在跑，就只报告状态，绝不再拉第二个。
    running = _matching_pids(str(profile))
    if running:
        # 空壳启动器：进程还在，但底下的 QQ 早就被杀掉了（更新、关机、手动结束后都可能这样）。
        # 这种壳会让「已经有一份在跑」的判断永远成立，用户看到的是一直「正在启动」、
        # 二维码不出来。只有确认它是空壳、而且已经活了一阵子，才清掉重拉。
        husks = _husk_launcher_pids(running)
        if husks:
            _kill_pids(husks, what="空壳 NapCat 启动器")
            LOGGER.info("清掉空壳 NapCat 启动器进程：%s", husks)
            result["stale_launcher_pids"] = husks
            running = [pid for pid in running if pid not in husks]
        if running:
            result.update(ok=True, already_running=True, pid=running[0], starting=True)
            return result
    if boot is None:
        result["error"] = _QQ_REQUIRED_ERROR if find_qq_exe() is None else "没找到 NapCat。点本页面的「一键接入」；装不上就把已有的 NapCat 整个放进 <数据目录>\\napcat\\ 再重试。"
        return result
    loader_error = _ensure_qq_loader(Path(boot["boot_exe"]).parent, Path(boot["qq_exe"]))
    if loader_error:
        result["error"] = loader_error
        return result
    # 先补齐 OneBot 配置再启动。NapCat 只在启动时读 config/onebot11_<uin>.json，
    # 那里没有启用的 httpServers 就永远不会开 3001 —— 用户扫码登录成功也什么都不发生。
    result["onebot_config"] = ensure_onebot_config(settings, engine=Path(boot["data_dir"]), uin=uin)
    if not result["onebot_config"].get("ok"):
        result["error"] = _onebot_config_failure(result["onebot_config"].get("error"))
        return result
    profile.mkdir(parents=True, exist_ok=True)
    # 清掉占着本安装 profile 的残留 QQ.exe：上次被杀掉启动器之后，QQ 常还挂在
    # 同一个 --user-data-dir 上。这时再拉 NapCat，新的 boot 会把参数交给已经在跑的
    # 那个 QQ 然后自己退出，用户看到的就是「点了启动、二维码不出来、引擎永远不上线」。
    result["reaped_orphans"] = _reap_profile_orphans(profile)
    cwd_dir = Path(boot["data_dir"])
    if not cwd_dir.is_dir():
        cwd_dir = Path(boot["boot_exe"]).parent  # 兜底：工作目录必须真实存在，否则 Popen 报 WinError 267
    command = [boot["boot_exe"], boot["qq_exe"], boot["hook_dll"]]
    if uin:
        command += ["-q", str(uin)]
    command += [f"--user-data-dir={profile}"]
    env = os.environ.copy()
    env.update({"NAPCAT_PATCH_PACKAGE": str(cwd_dir / "qqnt.json"), "NAPCAT_LOAD_PATH": str(cwd_dir / "loadNapCat.js"), "NAPCAT_MAIN_PATH": str(cwd_dir / "napcat.mjs"), "DATA_DIR": str(cwd_dir), "NAPCAT_WORKDIR": str(cwd_dir)})
    result["command"] = command
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        child = subprocess.Popen(command, cwd=cwd_dir, env=env, creationflags=flags)
        result.update(ok=True, pid=child.pid)
        # 拉起来就死 = 没真的起来。以前这里照样报 ok，用户只会看到「点了没反应、
        # 二维码不出来」。等一小会儿，确认它活着再算成功。
        poll = getattr(child, "poll", None)
        if callable(poll):
            deadline = time.monotonic() + _LAUNCH_LIVENESS_SECONDS
            while time.monotonic() < deadline and poll() is None:
                time.sleep(0.1)
            exit_code = poll()
            if exit_code is not None:
                result.update(
                    ok=False,
                    pid=None,
                    error=(
                        "NapCat 启动后立刻退出了（退出码 %s）。常见原因是上次退出时留下的 QQ 进程还占着同一个数据目录，"
                        "或者 QQ 目录里的加载器被安全软件拦住了。先点「重启引擎」清一遍；还不行就重启电脑再试。"
                        % exit_code
                    ),
                )
    except OSError as exc:
        result["error"] = f"{exc}。NapCat 引擎目录不可用，请在本目录 .env 里把 NOTICEHUB_NAPCAT_DIR 指向 NapCat 引擎目录（里面有 NapCatWinBootMain.exe 的那个）后重启。"
    return result


def _matching_pids(pattern: str) -> list[int]:
    """正在运行的、命令行里含 pattern 的 NapCat 启动器进程号（只查不杀）。

    必须按进程判断「在不在跑」，不能只看端口：NapCat 的 OneBot 端口要等扫码登录成功
    才监听，等待期间端口是空的。

    分两步是为了省钱：先用 tasklist 看有没有 NapCat 启动器（约 0.5 秒），一个都没有就
    直接返回，不必去问命令行（一次 CIM 要 3 秒以上）。
    """
    if not _named_pids(_NAPCAT_BOOT_EXE):
        return []
    needle = str(pattern).casefold()
    pids: list[int] = []
    for row in _process_details():
        if str(row.get("Name") or "").casefold() != _NAPCAT_BOOT_EXE.casefold():
            continue
        if needle not in str(row.get("CommandLine") or "").casefold():
            continue
        pid = row.get("ProcessId")
        if isinstance(pid, int):
            pids.append(pid)
        elif str(pid or "").isdigit():
            pids.append(int(str(pid)))
    return pids


def _reap_profile_orphans(profile: Path) -> list[int]:
    """清掉占着本安装 profile、但没有启动器带队的残留 QQ.exe。

    只认命令行里含本安装 profile 路径的 QQ 进程，同机上别的 QQ 一律不碰。
    探测失败（拿不到进程表）时返回空列表，绝不因为查不到就乱杀。
    """
    needle = str(profile).casefold()
    rows = _process_details()
    if not needle or not rows:
        return []
    killed: list[int] = []
    for row in rows:
        if str(row.get("Name") or "").casefold() != "qq.exe":
            continue
        if needle not in str(row.get("CommandLine") or "").casefold():
            continue
        raw = row.get("ProcessId")
        pid = raw if isinstance(raw, int) else (int(str(raw)) if str(raw or "").isdigit() else 0)
        if not pid:
            continue
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                check=False,
                timeout=5,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
        except subprocess.TimeoutExpired:
            LOGGER.warning("结束残留 QQ 进程 %s 超时，继续启动", pid)
            continue
        killed.append(pid)
    if killed:
        LOGGER.info("清掉 %d 个占着本安装 profile 的残留 QQ 进程：%s", len(killed), killed)
    return killed


def _kill_pids(pids: list[int], *, what: str = "进程") -> list[int]:
    """按 PID 结束进程树。只给「已经确认是自己这套安装的」进程用。"""
    for pid in pids:
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                check=False,
                timeout=5,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
        except subprocess.TimeoutExpired:
            LOGGER.warning("结束%s %s 超时，继续往下走", what, pid)
    return pids


def _wmi_age_seconds(text: Any) -> float | None:
    """WMI 的 CreationDate（形如 20261102190440.123456+480）→ 已经活了多久。"""
    digits = "".join(ch for ch in str(text or "")[:14] if ch.isdigit())
    if len(digits) != 14:
        return None
    try:
        started = datetime.datetime.strptime(digits, "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return max(0.0, time.time() - started.timestamp())


def _husk_launcher_pids(pids: list[int]) -> list[int]:
    """哪些启动器是空壳：底下没有 QQ.exe 子进程，而且已经活了超过 90 秒。

    刚拉起来的启动器要一两秒才把 QQ 拉起来，所以必须带时间门槛，
    否则「刚点完启动」的那一下会被误杀。查不到进程表就一律不算空壳。
    """
    targets = {int(pid) for pid in pids}
    if not targets:
        return []
    rows = _process_details()
    if not rows:
        return []
    children: dict[int, int] = {pid: 0 for pid in targets}
    ages: dict[int, float | None] = {}
    for row in rows:
        raw_pid = row.get("ProcessId")
        pid = raw_pid if isinstance(raw_pid, int) else (int(str(raw_pid)) if str(raw_pid or "").isdigit() else 0)
        if pid in targets:
            ages[pid] = _wmi_age_seconds(row.get("CreationDate"))
            continue
        raw_parent = row.get("ParentProcessId")
        parent = raw_parent if isinstance(raw_parent, int) else (int(str(raw_parent)) if str(raw_parent or "").isdigit() else 0)
        if parent in children and str(row.get("Name") or "").casefold() == "qq.exe":
            children[parent] += 1
    husks: list[int] = []
    for pid in targets:
        age = ages.get(pid)
        if children.get(pid, 0) == 0 and age is not None and age > 90.0:
            husks.append(pid)
    return husks


def _profile_dir(settings: Any, profile_dir: str | None = None) -> Path:
    """本安装给 NapCat 用的 --user-data-dir。launch() 与状态查询共用这一个定义。"""
    profile = Path(profile_dir) if profile_dir else Path(settings.data_dir) / "napcat-profile"
    return profile.resolve()


def running_pids(settings: Any, *, profile_dir: str | None = None) -> list[int]:
    """本安装自己的 NapCat 启动器进程号；没有就是空列表。

    按 profile 目录匹配，绝不按进程名：NapCatWinBootMain.exe 的命令行里必然含它自己的
    文件名，按名字匹配会把同机上别人的实例也算进来。
    """
    try:
        return _matching_pids(str(_profile_dir(settings, profile_dir)))
    except (OSError, ValueError):
        return []


def all_napcat_pids() -> list[int]:
    """这台机器上所有 NapCat 启动器进程（含用户自己手动起的那份），只查不杀。

    只用于判断「机器上确实有一份 NapCat 在跑，只是我们没连上」——issue #4 里用户
    手动在 CMD 起 NapCat 并登录成功，本程序却还显示未登录。
    绝不拿它停进程：按进程名匹配会把别人的实例一起踢下线（见 running_pids 的说明）。

    只看进程名，用 tasklist 就够，不必查命令行。
    """
    return _named_pids(_NAPCAT_BOOT_EXE)


def _kill_matching(pattern: str, *, kill_timeout: float = 5.0) -> list[int]:
    pids = _matching_pids(pattern)
    for pid in pids:
        try:
            proc = subprocess.run(["taskkill.exe", "/PID", str(pid), "/T", "/F"], timeout=kill_timeout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            code = getattr(proc, "returncode", 0)
            # 单测里 run 可能是 MagicMock（returncode 不是 int），别把假码当失败记。
            if isinstance(code, int) and code != 0:
                LOGGER.warning("taskkill 结束进程 %s 返回码 %s：可能没杀掉，稍后复查残留。", pid, code)
        except subprocess.TimeoutExpired:
            LOGGER.warning("结束进程 %s 超过 %.0f 秒没返回，继续退（可能停在确认对话框）。", pid, kill_timeout)
    return pids


def stop(settings: Any, *, fast: bool = False) -> dict[str, Any]:
    """停掉这套安装的 NapCat。

    ``fast=True`` 是给退出流程用的：只看 tasklist 里有没有启动器进程，
    没有就直接算「本来就没在跑」，不再去拉命令行全表（一次 CIM 三秒级）。
    判断「有」的情况仍然走完整匹配——绝不按进程名停，那会踢掉别人的实例。
    """
    # 停完要立刻反映真实状态：清缓存，别让状态栏还显示「在运行」。
    clear_probe_cache()
    result = {"ok": False, "stopped": [], "already_stopped": False, "error": None}
    if fast and not _named_pids(_NAPCAT_BOOT_EXE):
        result.update(ok=True, already_stopped=True)
        return result
    boot = detect_boot(Path(settings.data_dir))
    if boot is None:
        result.update(ok=True, already_stopped=True)
        return result
    try:
        pattern = str(Path(boot["boot_exe"]).parent)
        pids = _kill_matching(pattern)
        if not pids:
            # 换过安装目录时启动文件路径对不上，这里只允许回退到「本安装自己的 profile 目录」：
            # launch() 把它写进 --user-data-dir=，是这套安装独有的标记。
            # 绝不能退回按进程名停 —— NapCatWinBootMain.exe 的命令行里必然含它自己的文件名，
            # 按名字匹配等于杀掉这台机器上所有 NapCat 实例（别人的账号也会被一起踢下线）。
            pattern = str((Path(settings.data_dir) / "napcat-profile").resolve())
            pids = _kill_matching(pattern)
        if not pids:
            result.update(ok=True, already_stopped=True)
            return result
        # taskkill 可能被安全软件拦下，光看返回码/命令发出去不算「已停止」：
        # 短延时后复查进程表，残留非空就如实报失败，别让状态栏和启动按钮来回横跳。
        remaining: list[int] = []
        for _ in range(2):
            time.sleep(0.5)
            clear_probe_cache()
            remaining = _matching_pids(pattern)
            if not remaining:
                break
        if remaining:
            result["error"] = "没停干净：pid %s 还在（可手动结束这个进程）" % "、".join(str(p) for p in remaining)
            return result
        result.update(ok=True, stopped=pids)
    except (OSError, ValueError) as exc:
        result["error"] = str(exc)
    return result


def restart(settings: Any, *, uin: str | None = None, wait_seconds: float = 30) -> dict[str, Any]:
    """停掉正在运行的 NapCat 再启动一次：onebot11_*.json 只在 NapCat 启动时读取。"""
    result: dict[str, Any] = {"ok": False, "stopped": [], "already_stopped": False, "pid": None, "api_up": False, "waiting_for_login": False, "error": None}
    stopped = stop(settings)
    result["stopped"] = list(stopped.get("stopped") or [])
    result["already_stopped"] = bool(stopped.get("already_stopped"))
    if stopped.get("error"):
        result["error"] = stopped["error"]
        return result
    stop_port = _ports_from_url(getattr(settings, "napcat_api_url", ""), 3001)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and stop_port in _ports():
        time.sleep(0.5)
    qr = _qr_file(settings)
    stamp = _qr_token(qr)
    launched = launch(settings, uin=uin)
    result["pid"] = launched.get("pid")
    if not launched.get("ok"):
        detail = str(launched.get("error") or "").strip() or "启动 NapCat 失败"
        config = launched.get("onebot_config") or {}
        prefix = "引擎配置没写成功："
        if config:
            result["error"] = _onebot_config_failure(config.get("error") or detail, stopped=bool(result["stopped"]))
            return result
        if detail.startswith(prefix):
            # launch 自己已经套过一层外壳：只补「旧的已停」这句状态，别再叠一遍前缀。
            result["error"] = _onebot_config_failure(detail[len(prefix):], stopped=bool(result["stopped"]))
            return result
        # launch 的其它失败分支（端口被别的程序占着 / token 不一致 / 起来就立刻退了）给出来的
        # 已经是完整可执行的文案，直接透传；再套 _onebot_config_failure 那个「查目录权限、
        # 看 NOTICEHUB_NAPCAT_DIR」的外壳，下一步就指到目录权限上，跟真正的原因（token 不一致）对不上。
        result["error"] = detail if "重启引擎" in detail else detail.rstrip("。") + "。点「重启引擎」再试一次；还是不行就重启电脑。"
        return result
    port = _ports_from_url(getattr(settings, "napcat_api_url", ""), 3001)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while not result["api_up"] and time.monotonic() < deadline and _qr_token(qr) == stamp:
        result["api_up"] = wait_for_port(port, 0.5)
    # OneBot 的 HTTP 服务在 InitOneBot 里才启动，而那是登录成功之后的事：
    # 新实例写出登录二维码 ⇒ 它在等扫码，端口这会儿本来就不会开，别当成失败。
    result["waiting_for_login"] = bool(not result["api_up"] and _qr_token(qr) != stamp)
    # 动作发出去不等于做成了：既没接通接口、二维码也没换新，说明新实例压根没活起来
    # （比如端口被别的程序占着、或起来后立刻退了）。以前这里无条件报 ok=True，页面会
    # 说「引擎已重启」，用户对着那张没变的旧码反复扫——必须报失败并说清下一步。
    if result["api_up"] or result["waiting_for_login"]:
        result["ok"] = True
        return result
    detail = str(launched.get("error") or "").strip()
    result["error"] = "端口没起来、二维码也没换新，NapCat 没有真的重启成功" + (f"（{detail}）" if detail else "") + "。先点「重启引擎」再试一次；还是不行就看 NapCat 是不是已经被关掉了，或换台机器上的端口试试。"
    return result


def _qr_file(settings: Any) -> Path | None:
    """Return the newest QR among the active engine, data cache, and configured path."""
    return ttl_cache.get(_CACHE_QR, QR_CACHE_SECONDS, lambda: _qr_file_uncached(settings))


def _qr_file_uncached(settings: Any) -> Path | None:
    data_dir = Path(settings.data_dir)
    boot = detect_boot(data_dir)
    candidates: list[Path] = []
    if boot:
        candidates.append(Path(boot["data_dir"]) / "cache" / "qrcode.png")
        candidates.append(Path(boot["boot_exe"]).parent / "cache" / "qrcode.png")
    candidates.append(data_dir / "cache" / "qrcode.png")
    candidates.append(Path(getattr(settings, "napcat_qr_path", "")))
    found = [path for path in candidates if str(path) and path.is_file()]
    return max(found, key=lambda path: path.stat().st_mtime_ns) if found else None


def qrcode_bytes(settings: Any) -> bytes | None:
    path = _qr_file(settings)
    if path is None:
        return None
    try:
        return path.read_bytes()
    except OSError:
        return None


def _qr_token(path: Path | None) -> str:
    """二维码文件的变化标记（mtime+大小）；文件不在时为空串。"""
    try:
        info = path.stat()
    except (OSError, AttributeError):
        return ""
    return f"{info.st_mtime_ns}-{info.st_size}"


def qr_stamp(settings: Any) -> str:
    """页面只在标记变化时才重新取图，避免每 5 秒闪一次。"""
    return _qr_token(_qr_file(settings))


# NapCat 换码周期没有权威值：宿主自己定 120 秒，超过就提示用户换一张。
QR_STALE_SECONDS = 120.0


def qr_age_seconds(settings: Any, now: float | None = None) -> float | None:
    """二维码文件多久没被 NapCat 换新了；文件不在返回 None（没码不等于过期）。"""
    path = _qr_file(settings)
    if path is None:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    if mtime <= 0:
        return None
    return max(0.0, (time.time() if now is None else now) - mtime)


def qr_stale(settings: Any, now: float | None = None) -> bool:
    """二维码文件超过 QR_STALE_SECONDS 没被换新即视为过期。"""
    age = qr_age_seconds(settings, now)
    return age is not None and age > QR_STALE_SECONDS


def wait_for_port(port: int, timeout: float = 30) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if port in _ports():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


_CONNECTION_REFUSED_HINTS = ("10061", "积极拒绝", "Connection refused", "ECONNREFUSED", "拒绝")


def probe_failure_hint(exc: Exception) -> str:
    """把「连不上」翻译成用户能照做的下一步，不把 WinError 10061 原文甩给人。

    三种情况性质完全不同：端口在监听只是 token 不对 / 端口还没开（等待扫码）/
    接口卡住超时。以前一律回 str(exc)，页面上就出现「WebUI mutation not available」
    和「WinError 10061 积极拒绝」并排的自相矛盾（issue #4）。
    """
    if isinstance(exc, urllib.error.HTTPError):
        return (
            "OneBot 接口在监听，但这次请求被拒绝（HTTP %d）：多半是 token 不一致，"
            "核对 .env 里的 NOTICEHUB_NAPCAT_API_TOKEN 与 NapCat 那边的配置" % exc.code
        )
    if isinstance(exc, TimeoutError):
        return "OneBot 接口有响应但超时：NapCat 可能卡住了，点「重启引擎」再试"
    text = str(exc)
    if isinstance(exc, (ConnectionRefusedError, ConnectionResetError)) or any(
        hint in text for hint in _CONNECTION_REFUSED_HINTS
    ):
        return (
            "OneBot 接口（3001）还没监听：NapCat 要等手机扫码确认登录之后才开这个端口。"
            "如果 NapCat 窗口里已经登录成功，说明它没读到本程序写的 OneBot 配置，点「重启引擎」再试"
        )
    return "连不上 OneBot 接口：%s" % (text or "原因不明")


def _probe_api(api: str, token: str) -> tuple[bool, str]:
    """OneBot HTTP 服务有应答就算接通；是否已登录交给页面轮询状态去显示。"""
    try:
        result = _request(api, "POST", {}, token)
    except Exception as exc:  # noqa: BLE001
        return False, probe_failure_hint(exc)
    return True, json.dumps(result, ensure_ascii=False)


def _wait_for_new_qr(path: Path, before: int, timeout: float = 20) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        try:
            if path.is_file() and path.stat().st_mtime_ns != before:
                return True
        except OSError:
            pass
        time.sleep(0.5)
    return False


_PENDING_PACKAGE: dict[str, Any] = {}
# ponytail: 同时只允许一个安装流程，靠路由同步调用保证（同一进程两次并发 autosetup 会互相覆盖）。
_PENDING_MAX_AGE_SECONDS = 3600


def _drop_pending_package() -> None:
    """丢掉「已下载但还没确认指纹」的那份包（连同它的临时目录）。"""
    global _PENDING_PACKAGE
    pending = _PENDING_PACKAGE
    _PENDING_PACKAGE = {}
    folder = str(pending.get("folder") or "")
    if folder:
        try:
            shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass


def _sweep_stale_pending(data_dir: Path) -> None:
    """清掉放了一小时还没人确认的待装包（只认自己建的 napcat-pending-* 前缀）。"""
    try:
        for folder in data_dir.glob("napcat-pending-*"):
            if not folder.is_dir():
                continue
            try:
                age = time.time() - folder.stat().st_mtime
            except OSError:
                continue
            if age >= _PENDING_MAX_AGE_SECONDS:
                shutil.rmtree(folder, ignore_errors=True)
    except OSError:
        pass


def _download_package(settings: Any, source: str, on_progress: Callable[[dict[str, Any]], None] | None) -> dict[str, Any]:
    """下载一次安装包并算出 sha256，但**不安装**。给「先给指纹、用户确认后再装」用。

    体积上限与 ZIP 魔数检查跟 install() 保持一致；包落在 data_dir 下的临时目录里，
    确认后由 install(archive_path=...) 复用，装完/失败后由 _drop_pending_package() 删掉。
    """
    data_dir = Path(getattr(settings, "data_dir", "") or "")
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix="napcat-pending-", dir=data_dir))
    except OSError as error:
        return {"ok": False, "error": "无法创建下载临时目录：%s" % error}
    archive = folder / "NapCat.zip"
    total = 0
    try:
        _install_progress(on_progress, stage="download", downloaded_bytes=0, total_bytes=None)
        with urllib.request.urlopen(source, timeout=30) as response, archive.open("wb") as output:
            raw_length = response.headers.get("Content-Length") if getattr(response, "headers", None) is not None else None
            try:
                total_bytes = int(raw_length) if raw_length else None
            except (TypeError, ValueError):
                total_bytes = None
            if total_bytes is not None and total_bytes <= 0:
                total_bytes = None
            if total_bytes is not None:
                _install_progress(on_progress, stage="download", downloaded_bytes=0, total_bytes=total_bytes)
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > 500 * 1024 * 1024:
                    raise ValueError("下载文件超过 500 MB 上限")
                output.write(chunk)
                _install_progress(on_progress, stage="download", downloaded_bytes=total, total_bytes=total_bytes)
        if archive.read_bytes()[:4] != b"PK\x03\x04":
            raise ValueError("下载内容不是有效的压缩包（不是 ZIP 文件）")
        digest = _file_sha256(archive)
    except Exception as error:  # noqa: BLE001 - 失败原因要原样给用户
        shutil.rmtree(folder, ignore_errors=True)
        return {"ok": False, "error": str(error) or error.__class__.__name__}
    _install_progress(on_progress, stage="verify", downloaded_bytes=total, total_bytes=total)
    return {"ok": True, "path": str(archive), "folder": str(folder), "bytes": total, "sha256": digest}


def _autosetup_install(settings: Any, add: Callable[..., None], on_progress: Callable[[dict[str, Any]], None] | None,
                       *, accept_sha256: str = "") -> dict[str, Any]:
    """一键接入里「没装就先装」。返回 {ok, stage, error, reason, 以及 fingerprint 相关字段}。

    指纹未登记时走「下一次、停在校验点」：下载一次算出 sha256、**不安装**，把包留着；
    用户确认后带 accept_sha256 再来，复用那份包安装（下载计数仍是一次）。
    先查官方 QQ：NapCat 是挂在 QQ 上的引擎，没 QQ 就没必要下载几百 MB 再失败。
    """
    global _PENDING_PACKAGE
    data_dir = Path(getattr(settings, "data_dir", "") or "")
    alternative = "也可以把已有的 NapCat 整个放进 %s 后重试。" % (data_dir / "napcat")
    if find_qq_exe() is None:
        message = _QQ_REQUIRED_SHORT + QQ_NOT_FOUND_GUIDE
        add("find_qq", False, message)
        return {"ok": False, "stage": "qq_missing", "error": message, "reason": ""}
    source = download_url()
    accepted = str(accept_sha256 or "").strip().lower()
    known = _expected_package_sha256("NapCat.zip", NAPCAT_VERSION, data_dir)

    if accepted:
        pending = dict(_PENDING_PACKAGE)
        pending_path = Path(str(pending.get("path") or ""))
        if pending and pending_path.is_file():
            actual = str(pending.get("sha256") or "")
            if accepted != actual:
                _drop_pending_package()
                message = "指纹和这次下载到的不一致，已丢弃，请重新下载后再确认。"
                add("fingerprint", False, message)
                return {"ok": False, "stage": "fingerprint_required", "error": message, "reason": message,
                        "expected_sha256": actual, "download_url": source, "fingerprint_known": False}
            add("download", True, "复用已下载的安装包（不重新下载）")
            info = install(settings, on_progress=on_progress, accept_sha256=accepted, archive_path=pending_path)
            _drop_pending_package()
        else:
            # 已确认的指纹但没有留着的包（比如进程重启过）：照常下载安装，install() 会自己比对。
            add("download", True, "正在从 %s 下载安装（第一次要几分钟）" % source)
            info = install(settings, on_progress=on_progress, accept_sha256=accepted)
    elif known:
        # 指纹已登记（之前确认过）：直接下载安装，不用再打扰用户。
        add("download", True, "正在从 %s 下载安装（第一次要几分钟）" % source)
        info = install(settings, on_progress=on_progress)
    else:
        # 指纹未登记：下载一次、算指纹、**不安装**，停下等用户确认。
        # 上次下好却没点确认的那份先清掉（不然 29MB 会一直躺在 data_dir 里），
        # 顺手扫掉放了一小时以上的孤儿目录。
        _drop_pending_package()
        _sweep_stale_pending(data_dir)
        add("download", True, "正在从 %s 下载安装包（只下载、先不安装）" % source)
        got = _download_package(settings, source, on_progress)
        if not got.get("ok"):
            detail_text = str(got.get("error") or "下载失败")
            add("install", False, detail_text)
            reason = "从 %s 下载失败：%s" % (source, detail_text)
            return {"ok": False, "stage": "download_failed", "reason": reason,
                    "error": "%s（下载源：%s）。%s" % (detail_text, source, alternative)}
        _PENDING_PACKAGE = {"path": got["path"], "folder": got["folder"], "sha256": got["sha256"], "source": source}
        digest = str(got["sha256"])
        shown = digest[:16]
        add("fingerprint", False, "安装包已下载并算出指纹 %s…，未安装，等确认" % shown)
        message = ("安装包已下好，第一次安装需要你确认一次它的指纹：%s（来源 %s）。"
                   "确认没问题就点「确认安装」，不用重新下载。" % (digest, source))
        return {"ok": False, "stage": "fingerprint_required", "error": message, "reason": "",
                "expected_sha256": digest, "download_url": source, "fingerprint_known": False}

    if info.get("ok"):
        add("install", True, "NapCat 已安装到 %s" % (info.get("root") or data_dir / "napcat"))
        return {"ok": True, "stage": "ok", "error": "", "reason": ""}
    detail_text = str(info.get("error") or "安装失败")
    add("install", False, detail_text)
    if info.get("sha256"):
        # 兜底：install() 自己判出「指纹没登记」（例如登记表被清掉）。同样交给用户确认。
        digest = str(info.get("sha256"))
        shown = digest[:16]
        message = "首次安装需要确认一次安装包指纹：%s…。确认来源无误后点「确认安装」。" % shown
        add("fingerprint", False, "安装包指纹未登记，已下载并算出 %s…，未安装" % shown)
        return {"ok": False, "stage": "fingerprint_required", "error": message,
                "reason": message, "expected_sha256": digest, "download_url": source,
                "fingerprint_known": False}
    reason = "从 %s 下载失败：%s" % (source, detail_text)
    return {"ok": False, "stage": "download_failed", "reason": reason,
            "error": "%s（下载源：%s）。%s" % (detail_text, source, alternative)}


def auto_setup(settings: Any, *, on_step: Callable[[dict[str, Any]], None] | None = None,
               on_progress: Callable[[dict[str, Any]], None] | None = None,
               accept_sha256: str = "") -> dict[str, Any]:
    # 一键接入里包含安装/启动/重启，动作后状态必须立刻刷新。
    clear_probe_cache()
    steps: list[dict[str, Any]] = []
    def add(n: str, ok: bool, d: str):
        _step(steps, n, ok, d)
        if on_step: on_step(steps[-1])

    def detail(**fields: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False, "steps": steps, "qrcode_path": None, "uin": None, "applied_via": None,
            "restart_required": False, "restarted": False, "waiting_for_login": False,
            "stage": "launch_failed", "error": None,
        }
        payload.update(fields)
        return payload

    roots = find_roots()
    if not roots:
        # 「一键接入」真正一键：没装就先装，装完继续走配置/启动/出码。
        # 注意别在安装前塞一条 ok:false 的 find_roots：前端展示「第一条 ok:false」，
        # 那条会把真正的失败原因（缺 QQ / 下载失败 / 待确认指纹）盖住。
        installed = _autosetup_install(settings, add, on_progress, accept_sha256=accept_sha256)
        if not installed["ok"]:
            fields = {"stage": installed["stage"], "error": installed["error"]}
            # 指纹要确认时 expected_sha256 可能就是 null（没下载算不出来），但键必须在：
            # 前端按字段名分支，缺键和 null 是两种读法。
            for extra in ("reason", "expected_sha256", "download_url", "fingerprint_known"):
                if extra in installed:
                    fields[extra] = installed[extra]
            return detail(**fields)
        roots = find_roots()
        if not roots:
            message = "NapCat 装好了但没找到可用的配置目录：点「重启引擎」重试；还是不行就把日志附给我们。"
            add("find_roots", False, message)
            return detail(stage="launch_failed", error=message)
    boot = detect_boot(Path(settings.data_dir))
    preferred = Path(boot["data_dir"]).resolve() if boot and boot.get("data_dir") else None
    root = max(roots, key=lambda r: (preferred is not None and r.root.resolve() == preferred, r.live, _qr_mtime(r), _root_mtime(r)))
    add("find_roots", True, str(root.root))
    uin = root.uins[0] if root.uins else ""
    applied = None
    config_changed = False
    try:
        endpoint = f"http://127.0.0.1:{root.webui_port}/api/OB11Config/GetConfig"
        _request(endpoint, token=root.webui_token)
        # WebUI 的写接口按版本变，写文件才是确定的；这里只借读接口确认 WebUI 活着。
        raise RuntimeError("WebUI 接口按版本不同写不进去，改用配置文件")
    except Exception:  # noqa: BLE001 —— WebUI 读不通也照样写文件，不阻断
        try:
            before = _onebot_runtime_fields(root.root, uin)
            _file_config(root.root, uin, settings)
            # NapCat 只在启动时读这些字段：引擎已经在跑、且配置真的变了时，
            # 写完不会立刻生效，得明确告诉用户去重启，别静默当成功。
            config_changed = before != _onebot_runtime_fields(root.root, uin)
        except Exception as config_exc:
            failure = _onebot_config_failure(config_exc)
            add("configure_onebot", False, failure)
            return detail(uin=uin or None, error=failure)
        applied = "file"
        add("configure_onebot", True, "已直接改配置文件：%s" % (root.root / 'config' / ('onebot11_' + uin + '.json' if uin else 'onebot11.json')))
    qr = root.root / "cache" / "qrcode.png"
    try:
        qr_before = qr.stat().st_mtime_ns if qr.is_file() else 0
    except OSError:
        qr_before = 0
    api = f"http://127.0.0.1:{_ports_from_url(getattr(settings, 'napcat_api_url', ''), 3001)}/get_login_info"
    api_token = getattr(settings, "napcat_api_token", "")
    listening, probe_detail = _probe_api(api, api_token)
    restarted = False
    restart_error = None
    waiting = False
    if not listening and applied == "file":
        # NapCat 只在启动时读 onebot11_*.json：配置写完不重启，API 端口永远不会开。
        info = restart(settings, uin=uin)
        restarted = bool(info.get("ok"))
        restart_error = info.get("error")
        add("restart", restarted, f"已重启 NapCat（进程 {info.get('pid')}），需要用手机重新扫码登录" if restarted else f"重启 NapCat 失败：{restart_error or '未知错误'}")
        if restarted:
            listening, probe_detail = _probe_api(api, api_token)
            qr_changed = _wait_for_new_qr(qr, qr_before)
            waiting = bool((qr_changed or info.get("waiting_for_login")) and not listening)
    qr_path = None
    if qr.is_file():
        target = Path(getattr(settings, "napcat_qr_path", qr))
        if not target.is_absolute():
            target = Path(getattr(settings, "data_dir", Path.cwd())) / target
        target = target.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(qr.read_bytes())
        qr_path = str(target)
    add("qrcode", qr_path is not None, qr_path or "还没有二维码：NapCat 要先启动并等你扫码登录后才会生成")
    connected = listening or waiting
    connect_detail = probe_detail if listening else ("正在等手机扫码登录 QQ：扫码成功后会自动连上，不用再点一键接入。" if waiting else probe_detail)
    add("connect", connected, connect_detail)
    if connected:
        fields: dict[str, Any] = {
            "ok": True, "qrcode_path": qr_path, "uin": uin or None, "applied_via": applied,
            "restarted": restarted, "waiting_for_login": waiting,
            "stage": "waiting_for_login" if waiting else "ok",
        }
        if applied == "file" and config_changed and listening and not restarted:
            fields["restart_required"] = True
            fields["restart_hint"] = "配置已写入，重启引擎后生效"
        return detail(**fields)
    failure = _onebot_config_failure((restart_error if not restarted else probe_detail) or "NapCat 接入端口没有起来")
    if not restarted and restart_error and find_qq_exe() is None:
        failure = _QQ_REQUIRED_SHORT + QQ_NOT_FOUND_GUIDE
        return detail(qrcode_path=qr_path, uin=uin or None, applied_via=applied, stage="qq_missing", error=failure)
    return detail(qrcode_path=qr_path, uin=uin or None, applied_via=applied, restarted=restarted,
                  restart_required=bool(applied == "file"), stage="launch_failed", error=failure)
