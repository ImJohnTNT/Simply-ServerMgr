#!/usr/bin/env python3
"""Local Minecraft server manager."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
import zipfile
from collections import deque
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

APP_NAME = "MC Server Manager"
ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DATA_DIR = Path.home() / "AppData" / "Local" / "MCServerManager"
CONFIG_PATH = DATA_DIR / "servers.json"
PORT_PATH = DATA_DIR / "port.txt"
MANAGED_DIR = DATA_DIR / "imported"
LEGACY_DATA_DIR = Path(os.environ.get("LOCALAPPDATA", DATA_DIR)) / "MCServerManager"
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
TEXT_EXTS = {
    ".txt", ".properties", ".yml", ".yaml", ".json", ".toml", ".cfg", ".conf",
    ".ini", ".md", ".log", ".xml", ".csv", ".mcmeta", ".lang", ".snbt",
    ".json5", ".bat", ".cmd", ".ps1", ".sh", ".env", ".html", ".css", ".js",
}
MAX_EDIT_BYTES = 2_000_000
MAX_LOG_LINES = 4000
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b].*?\x07")
WIN_ARG_RE = re.compile(r'"([^"]*)"|(\S+)')


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MANAGED_DIR.mkdir(parents=True, exist_ok=True)
    if LEGACY_DATA_DIR.resolve() != DATA_DIR.resolve():
        legacy_config = LEGACY_DATA_DIR / "servers.json"
        if legacy_config.exists() and not CONFIG_PATH.exists():
            shutil.copy2(legacy_config, CONFIG_PATH)


def load_config() -> dict[str, Any]:
    ensure_dirs()
    if not CONFIG_PATH.exists():
        return {"servers": []}
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"servers": []}


def save_config(config: dict[str, Any]) -> None:
    ensure_dirs()
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(config, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


def find_free_port(start: int = 8765) -> int:
    for port in range(start, start + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("No free localhost port found")


def split_windows_args(command: str) -> list[str]:
    return [a or b for a, b in WIN_ARG_RE.findall(command) if a or b]


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text).replace("\r", "")


def is_probably_text(path: Path) -> bool:
    if path.suffix.lower() in TEXT_EXTS:
        return True
    if path.suffix:
        return False
    try:
        chunk = path.read_bytes()[:2048]
    except OSError:
        return False
    if b"\x00" in chunk:
        return False
    return True


def safe_join(root: Path, relative: str) -> Path:
    root = root.resolve()
    relative = (relative or "").replace("\\", "/").lstrip("/")
    target = (root / relative).resolve()
    target.relative_to(root)
    return target


def read_text_file(path: Path) -> str:
    data = path.read_bytes()
    for encoding in ("utf-8", "utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def java_version(java_exe: str) -> str:
    try:
        result = subprocess.run(
            [java_exe, "-version"],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        text = (result.stderr or result.stdout or "").strip().splitlines()
        return text[0] if text else "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"


def discover_java() -> list[dict[str, str]]:
    found: list[Path] = []

    def add(path: Path | None) -> None:
        if not path:
            return
        try:
            resolved = path.resolve()
        except OSError:
            return
        if resolved.is_file() and resolved not in found:
            found.append(resolved)

    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        add(Path(java_home) / "bin" / "java.exe")
        add(Path(java_home) / "bin" / "java")

    which = shutil.which("java")
    if which:
        add(Path(which))

    search_roots = [
        Path.home() / ".jdks",
        Path(r"C:\Program Files\Java"),
        Path(r"C:\Program Files\Eclipse Adoptium"),
        Path(r"C:\Program Files\Amazon Corretto"),
        Path(r"C:\Program Files\Microsoft"),
        Path(r"C:\Program Files\Zulu"),
        Path.home() / "curseforge" / "minecraft" / "Install" / "java",
    ]
    for root in search_roots:
        if not root.exists():
            continue
        for exe in root.rglob("java.exe"):
            if exe.parent.name.lower() == "bin":
                add(exe)

    javas = []
    for exe in found:
        javas.append({"path": str(exe), "version": java_version(str(exe))})
    return javas


def bundled_java(server_dir: Path) -> Path | None:
    jre_dir = server_dir / "jre"
    if jre_dir.exists():
        matches = sorted(jre_dir.rglob("java.exe"))
        if matches:
            return matches[0]
    runtime = server_dir / "runtime"
    if runtime.exists():
        matches = sorted(runtime.rglob("java.exe"))
        if matches:
            return matches[0]
    return None


def parse_start_script(server_dir: Path) -> str | None:
    for name in ("run.bat", "start.bat", "Start.bat", "startserver.bat", "ServerStart.bat", "launch.bat"):
        script = server_dir / name
        if not script.exists():
            continue
        try:
            lines = script.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for raw in lines:
            line = raw.strip()
            lower = line.lower()
            if not line or lower.startswith("rem") or lower.startswith("::") or lower.startswith("@echo"):
                continue
            if "java" in lower and ("-jar" in lower or "@" in line or "win_args" in lower or "unix_args" in lower):
                line = line.replace("%*", "").strip()
                return line
    return None


def find_args_file(server_dir: Path) -> Path | None:
    patterns = [
        "libraries/net/minecraftforge/forge/*/win_args.txt",
        "libraries/net/neoforged/neoforge/*/win_args.txt",
        "libraries/net/neoforged/forge/*/win_args.txt",
    ]
    matches: list[Path] = []
    for pattern in patterns:
        matches.extend(server_dir.glob(pattern))
    if matches:
        return sorted(matches)[-1]
    return None


def find_server_jar(server_dir: Path) -> Path | None:
    preferred = [
        "fabric-server-launch.jar",
        "quilt-server-launch.jar",
        "paper.jar",
        "purpur.jar",
        "spigot.jar",
        "server.jar",
        "minecraft_server.jar",
        "forge.jar",
    ]
    for name in preferred:
        path = server_dir / name
        if path.exists():
            return path
    jars = [
        p for p in server_dir.glob("*.jar")
        if p.is_file() and "installer" not in p.name.lower()
    ]
    if len(jars) == 1:
        return jars[0]
    for jar in jars:
        lower = jar.name.lower()
        if any(token in lower for token in ("paper", "purpur", "spigot", "fabric", "forge", "server", "mohist", "arclight")):
            return jar
    return None


def detect_server(server_dir: Path) -> dict[str, Any]:
    server_dir = server_dir.resolve()
    info: dict[str, Any] = {
        "path": str(server_dir),
        "kind": "unknown",
        "jar": None,
        "args_file": None,
        "script": None,
        "bundled_java": None,
        "has_eula": (server_dir / "eula.txt").exists(),
        "eula_accepted": False,
        "has_properties": (server_dir / "server.properties").exists(),
        "motd": "",
        "port": "",
    }
    bundled = bundled_java(server_dir)
    if bundled:
        info["bundled_java"] = str(bundled)

    eula = server_dir / "eula.txt"
    if eula.exists():
        text = read_text_file(eula).lower()
        info["eula_accepted"] = "eula=true" in text.replace(" ", "")

    props = server_dir / "server.properties"
    if props.exists():
        for line in read_text_file(props).splitlines():
            if line.startswith("motd="):
                info["motd"] = line.split("=", 1)[1]
            elif line.startswith("server-port="):
                info["port"] = line.split("=", 1)[1]

    args_file = find_args_file(server_dir)
    jar = find_server_jar(server_dir)
    script = parse_start_script(server_dir)
    info["script"] = script
    if args_file:
        info["kind"] = "forge" if "minecraftforge" in str(args_file).lower() else "neoforge"
        info["args_file"] = str(args_file.relative_to(server_dir)).replace("\\", "/")
    elif jar and "fabric" in jar.name.lower():
        info["kind"] = "fabric"
        info["jar"] = jar.name
    elif jar and "quilt" in jar.name.lower():
        info["kind"] = "quilt"
        info["jar"] = jar.name
    elif jar:
        info["kind"] = "jar"
        info["jar"] = jar.name
    elif script:
        info["kind"] = "script"
    return info


def parse_java_major(version_text: str) -> int | None:
    match = re.search(r'version "(\d+)', version_text)
    if match:
        return int(match.group(1))
    match = re.search(r"\b(\d+)\.\d+", version_text)
    return int(match.group(1)) if match else None


def infer_required_java(server_dir: Path, detected: dict[str, Any]) -> int:
    haystacks = [
        detected.get("args_file") or "",
        detected.get("jar") or "",
        detected.get("script") or "",
    ]
    versions_dir = server_dir / "versions"
    if versions_dir.exists():
        haystacks.extend(p.name for p in versions_dir.iterdir())
    blob = " ".join(haystacks)
    match = re.search(r"1\.(\d+)(?:\.(\d+))?", blob)
    if match:
        minor = int(match.group(1))
        patch = int(match.group(2) or 0)
        if minor <= 16:
            return 8
        if minor == 17:
            return 16
        if minor < 20 or (minor == 20 and patch <= 4):
            return 17
        return 21
    if detected.get("kind") in {"forge", "neoforge"}:
        return 17
    return 21


def default_java_for(server: dict[str, Any], javas: list[dict[str, str]]) -> str:
    if server.get("java_path"):
        return server["java_path"]
    server_dir = Path(server["path"])
    detected = detect_server(server_dir)
    if detected.get("bundled_java"):
        return detected["bundled_java"]
    script = detected.get("script") or ""
    parts = split_windows_args(script) if script else []
    if parts and "java" in Path(parts[0]).name.lower():
        candidate = server_dir / parts[0]
        if candidate.exists():
            return str(candidate.resolve())
        if Path(parts[0]).exists():
            return str(Path(parts[0]).resolve())
    required = infer_required_java(server_dir, detected)
    ranked: list[tuple[int, str]] = []
    for java in javas:
        major = parse_java_major(java.get("version") or "")
        if major is None:
            continue
        ranked.append((major, java["path"]))
    compatible = [item for item in ranked if item[0] >= required]
    if compatible:
        compatible.sort(key=lambda item: (item[0] != required, item[0], item[1]))
        return compatible[0][1]
    if ranked:
        ranked.sort(key=lambda item: item[0], reverse=True)
        return ranked[0][1]
    return "java"


def build_command(server: dict[str, Any], javas: list[dict[str, str]]) -> list[str]:
    custom = (server.get("custom_command") or "").strip()
    if custom:
        return split_windows_args(custom)

    server_dir = Path(server["path"])
    detected = detect_server(server_dir)
    java = default_java_for(server, javas)
    min_mem = (server.get("min_memory") or "2G").strip()
    max_mem = (server.get("max_memory") or "4G").strip()
    extra_jvm = split_windows_args(server.get("extra_jvm_args") or "")
    extra_args = split_windows_args(server.get("extra_args") or "")

    if detected.get("args_file"):
        cmd = [java]
        user_args = server_dir / "user_jvm_args.txt"
        if user_args.exists() and not server.get("override_memory"):
            cmd.append("@user_jvm_args.txt")
        else:
            cmd.extend([f"-Xms{min_mem}", f"-Xmx{max_mem}"])
        cmd.extend(extra_jvm)
        cmd.append("@" + detected["args_file"])
        cmd.append("nogui")
        cmd.extend(extra_args)
        return cmd

    jar_name = detected.get("jar")
    if jar_name:
        cmd = [java, f"-Xms{min_mem}", f"-Xmx{max_mem}", *extra_jvm, "-jar", jar_name, "nogui", *extra_args]
        return cmd

    script = detected.get("script")
    if script:
        parts = split_windows_args(script)
        if parts:
            first = parts[0]
            if "java" in Path(first).name.lower():
                parts[0] = java if not (server_dir / first).exists() and not Path(first).exists() else str((server_dir / first).resolve() if (server_dir / first).exists() else Path(first))
            if "nogui" not in [p.lower() for p in parts]:
                parts.append("nogui")
            return parts

    raise RuntimeError("Could not find a server jar, Forge args file, or start script in this folder.")


def pick_path(kind: str) -> str:
    ensure_dirs()
    if kind == "zip":
        dialog_setup = """
$dialog = New-Object System.Windows.Forms.OpenFileDialog
$dialog.Title = 'Import Minecraft server zip'
$dialog.Filter = 'Zip archives (*.zip)|*.zip|All files (*.*)|*.*'
$dialog.Multiselect = $false
"""
        result_expr = "$dialog.FileName"
    elif kind == "java":
        dialog_setup = """
$dialog = New-Object System.Windows.Forms.OpenFileDialog
$dialog.Title = 'Select java.exe'
$dialog.Filter = 'Java (java.exe)|java.exe|All files (*.*)|*.*'
$dialog.Multiselect = $false
"""
        result_expr = "$dialog.FileName"
    elif kind == "dest":
        dialog_setup = """
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = 'Choose folder to extract the server into'
$dialog.ShowNewFolderButton = $true
"""
        result_expr = "$dialog.SelectedPath"
    else:
        dialog_setup = """
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = 'Import Minecraft server folder'
$dialog.ShowNewFolderButton = $false
"""
        result_expr = "$dialog.SelectedPath"

    script = f"""
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.WindowState = 'Minimized'
$owner.Opacity = 0
$owner.Show()
{dialog_setup}
$result = $dialog.ShowDialog($owner)
$owner.Close()
if ($result -eq [System.Windows.Forms.DialogResult]::OK) {{
  [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
  Write-Output {result_expr}
}}
"""
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-STA",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        capture_output=True,
        text=True,
        timeout=300,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "Could not open the file picker.").strip()
        raise RuntimeError(detail)
    return (result.stdout or "").strip()


class ServerRuntime:
    def __init__(self, server_id: str) -> None:
        self.server_id = server_id
        self.process: subprocess.Popen[bytes] | None = None
        self.status = "stopped"
        self.lines: deque[dict[str, Any]] = deque(maxlen=MAX_LOG_LINES)
        self.seq = 0
        self.lock = threading.Lock()
        self.started_at: float | None = None
        self.exit_code: int | None = None

    def append(self, text: str, source: str = "server") -> None:
        text = strip_ansi(text).rstrip("\n")
        if text == "":
            return
        with self.lock:
            self.seq += 1
            self.lines.append({"seq": self.seq, "text": text, "source": source, "ts": time.time()})

    def snapshot(self, since: int = 0) -> dict[str, Any]:
        with self.lock:
            lines = [line for line in self.lines if line["seq"] > since]
            running = self.process is not None and self.process.poll() is None
            return {
                "status": self.status if running or self.status in {"starting", "stopping"} else ("stopped" if not running else self.status),
                "running": running,
                "seq": self.seq,
                "lines": lines,
                "started_at": self.started_at,
                "exit_code": self.exit_code,
                "pid": self.process.pid if running and self.process else None,
            }


class Manager:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.config = load_config()
        self.runtimes: dict[str, ServerRuntime] = {}
        self.java_cache = discover_java()
        self.java_cache_at = time.time()

    def javas(self) -> list[dict[str, str]]:
        if time.time() - self.java_cache_at > 60:
            self.java_cache = discover_java()
            self.java_cache_at = time.time()
        return self.java_cache

    def runtime(self, server_id: str) -> ServerRuntime:
        if server_id not in self.runtimes:
            self.runtimes[server_id] = ServerRuntime(server_id)
        return self.runtimes[server_id]

    def get_server(self, server_id: str) -> dict[str, Any]:
        for server in self.config["servers"]:
            if server["id"] == server_id:
                return server
        raise KeyError("Server not found")

    def public_server(self, server: dict[str, Any]) -> dict[str, Any]:
        runtime = self.runtime(server["id"])
        snap = runtime.snapshot()
        detected = detect_server(Path(server["path"])) if Path(server["path"]).exists() else {}
        command = []
        command_error = None
        try:
            command = build_command(server, self.javas())
        except Exception as exc:  # noqa: BLE001
            command_error = str(exc)
        return {
            **server,
            "detected": detected,
            "status": snap["status"] if snap["running"] or snap["status"] in {"starting", "stopping"} else "stopped",
            "running": snap["running"],
            "pid": snap["pid"],
            "started_at": snap["started_at"],
            "exit_code": snap["exit_code"],
            "command": command,
            "command_error": command_error,
            "exists": Path(server["path"]).exists(),
        }

    def list_servers(self) -> list[dict[str, Any]]:
        with self.lock:
            return [self.public_server(server) for server in self.config["servers"]]

    def import_folder(self, path: str, name: str | None = None, copy: bool = False) -> dict[str, Any]:
        source = Path(path).expanduser().resolve()
        if not source.is_dir():
            raise RuntimeError("That folder does not exist.")
        detected = detect_server(source)
        if detected["kind"] == "unknown" and not detected["has_properties"]:
            raise RuntimeError("This folder does not look like a Minecraft server. Import a folder that contains a server jar, Forge files, or server.properties.")

        dest = source
        if copy:
            dest_name = re.sub(r"[^A-Za-z0-9._-]+", "-", source.name).strip("-") or "server"
            dest = MANAGED_DIR / f"{dest_name}-{uuid.uuid4().hex[:6]}"
            shutil.copytree(source, dest)

        with self.lock:
            for existing in self.config["servers"]:
                if Path(existing["path"]).resolve() == dest.resolve():
                    raise RuntimeError("That server is already imported.")
            server = {
                "id": uuid.uuid4().hex[:10],
                "name": name or source.name,
                "path": str(dest),
                "java_path": default_java_for({"path": str(dest), "java_path": detected.get("bundled_java") or ""}, self.javas()),
                "min_memory": "2G",
                "max_memory": "4G",
                "override_memory": False,
                "extra_jvm_args": "",
                "extra_args": "",
                "custom_command": "",
                "imported_at": time.time(),
            }
            if detected["kind"] in {"forge", "neoforge"}:
                server["max_memory"] = "8G"
            self.config["servers"].append(server)
            save_config(self.config)
            return self.public_server(server)

    def import_zip(self, zip_path: str, dest_parent: str | None = None) -> dict[str, Any]:
        archive = Path(zip_path).expanduser().resolve()
        if not archive.is_file():
            raise RuntimeError("Zip file not found.")
        parent = Path(dest_parent).expanduser().resolve() if dest_parent else MANAGED_DIR
        parent.mkdir(parents=True, exist_ok=True)
        folder_name = re.sub(r"[^A-Za-z0-9._-]+", "-", archive.stem).strip("-") or "server"
        dest = parent / folder_name
        if dest.exists():
            dest = parent / f"{folder_name}-{uuid.uuid4().hex[:6]}"
        dest.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(dest)

        children = [p for p in dest.iterdir() if p.name != "__MACOSX"]
        server_root = dest
        if len(children) == 1 and children[0].is_dir():
            nested = detect_server(children[0])
            if nested["kind"] != "unknown" or nested["has_properties"]:
                server_root = children[0]
        return self.import_folder(str(server_root), name=archive.stem, copy=False)

    def update_server(self, server_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "name", "java_path", "min_memory", "max_memory", "override_memory",
            "extra_jvm_args", "extra_args", "custom_command",
        }
        with self.lock:
            server = self.get_server(server_id)
            for key, value in patch.items():
                if key in allowed:
                    server[key] = value
            save_config(self.config)
            return self.public_server(server)

    def remove_server(self, server_id: str) -> None:
        runtime = self.runtime(server_id)
        if runtime.process and runtime.process.poll() is None:
            raise RuntimeError("Stop the server before removing it.")
        with self.lock:
            self.config["servers"] = [s for s in self.config["servers"] if s["id"] != server_id]
            save_config(self.config)

    def accept_eula(self, server_id: str) -> dict[str, Any]:
        server = self.get_server(server_id)
        path = Path(server["path"]) / "eula.txt"
        path.write_text(
            "# By changing the setting below to TRUE you are indicating your agreement to our EULA (https://aka.ms/MinecraftEULA).\n"
            "eula=true\n",
            encoding="utf-8",
        )
        return self.public_server(server)

    def start(self, server_id: str) -> dict[str, Any]:
        with self.lock:
            server = self.get_server(server_id)
            runtime = self.runtime(server_id)
            if runtime.process and runtime.process.poll() is None:
                raise RuntimeError("Server is already running.")
            server_dir = Path(server["path"])
            if not server_dir.exists():
                raise RuntimeError("Server folder is missing.")
            detected = detect_server(server_dir)
            if not detected.get("eula_accepted"):
                raise PermissionError("EULA")
            command = build_command(server, self.javas())
            runtime.status = "starting"
            runtime.exit_code = None
            runtime.started_at = time.time()
            runtime.append(f"Starting: {' '.join(command)}", "manager")
            creationflags = 0
            if os.name == "nt":
                creationflags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
            try:
                process = subprocess.Popen(
                    command,
                    cwd=str(server_dir),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    bufsize=0,
                    creationflags=creationflags,
                )
            except OSError as exc:
                runtime.status = "stopped"
                runtime.append(f"Failed to start: {exc}", "manager")
                raise RuntimeError(f"Failed to start Java process: {exc}") from exc
            runtime.process = process
            threading.Thread(target=self._pump_output, args=(server_id, process), daemon=True).start()
            return self.public_server(server)

    def _pump_output(self, server_id: str, process: subprocess.Popen[bytes]) -> None:
        runtime = self.runtime(server_id)
        assert process.stdout is not None
        buffer = b""
        try:
            while True:
                chunk = process.stdout.read(1)
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    raw, buffer = buffer.split(b"\n", 1)
                    line = raw.decode("utf-8", errors="replace")
                    runtime.append(line)
                    if runtime.status == "starting" and ("Done (" in line or "For help, type" in line):
                        runtime.status = "running"
            if buffer:
                runtime.append(buffer.decode("utf-8", errors="replace"))
        except Exception as exc:  # noqa: BLE001
            runtime.append(f"Console reader error: {exc}", "manager")
        code = process.wait()
        runtime.exit_code = code
        runtime.status = "stopped"
        runtime.append(f"Server process exited with code {code}.", "manager")

    def send_command(self, server_id: str, command: str) -> None:
        runtime = self.runtime(server_id)
        process = runtime.process
        if not process or process.poll() is not None or not process.stdin:
            raise RuntimeError("Server is not running.")
        payload = command.rstrip("\n") + "\n"
        process.stdin.write(payload.encode("utf-8"))
        process.stdin.flush()
        runtime.append(f"> {command}", "input")

    def stop(self, server_id: str, force: bool = False) -> dict[str, Any]:
        server = self.get_server(server_id)
        runtime = self.runtime(server_id)
        process = runtime.process
        if not process or process.poll() is not None:
            runtime.status = "stopped"
            return self.public_server(server)
        runtime.status = "stopping"
        if force:
            runtime.append("Force stopping server process...", "manager")
            self._kill(process)
        else:
            runtime.append("Sending stop command...", "manager")
            try:
                self.send_command(server_id, "stop")
            except Exception:
                self._kill(process)
            deadline = time.time() + 25
            while time.time() < deadline and process.poll() is None:
                time.sleep(0.2)
            if process.poll() is None:
                runtime.append("Server did not stop in time; terminating process.", "manager")
                self._kill(process)
        return self.public_server(server)

    def restart(self, server_id: str) -> dict[str, Any]:
        self.stop(server_id)
        time.sleep(0.6)
        return self.start(server_id)

    def _kill(self, process: subprocess.Popen[bytes]) -> None:
        if process.poll() is not None:
            return
        try:
            process.terminate()
            process.wait(timeout=8)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    def list_files(self, server_id: str, relative: str) -> dict[str, Any]:
        server = self.get_server(server_id)
        root = Path(server["path"])
        folder = safe_join(root, relative)
        if not folder.exists() or not folder.is_dir():
            raise RuntimeError("Folder not found.")
        entries = []
        for child in sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            try:
                stat = child.stat()
            except OSError:
                continue
            entries.append(
                {
                    "name": child.name,
                    "path": str(child.relative_to(root)).replace("\\", "/"),
                    "dir": child.is_dir(),
                    "size": 0 if child.is_dir() else stat.st_size,
                    "mtime": stat.st_mtime,
                    "text": (not child.is_dir()) and is_probably_text(child),
                }
            )
        rel = "" if folder == root.resolve() else str(folder.relative_to(root.resolve())).replace("\\", "/")
        return {"path": rel, "entries": entries}

    def read_file(self, server_id: str, relative: str) -> dict[str, Any]:
        server = self.get_server(server_id)
        root = Path(server["path"])
        path = safe_join(root, relative)
        if not path.exists() or not path.is_file():
            raise RuntimeError("File not found.")
        size = path.stat().st_size
        text_file = is_probably_text(path)
        if not text_file:
            return {"path": relative, "binary": True, "size": size, "content": None, "editable": False}
        if size > MAX_EDIT_BYTES:
            return {
                "path": relative,
                "binary": False,
                "size": size,
                "content": read_text_file(path)[:MAX_EDIT_BYTES] + "\n\n[File truncated for viewing]",
                "editable": False,
            }
        return {
            "path": relative,
            "binary": False,
            "size": size,
            "content": read_text_file(path),
            "editable": True,
        }

    def write_file(self, server_id: str, relative: str, content: str) -> dict[str, Any]:
        server = self.get_server(server_id)
        root = Path(server["path"])
        path = safe_join(root, relative)
        if path.exists() and path.is_dir():
            raise RuntimeError("Cannot overwrite a folder.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        return self.read_file(server_id, relative)

    def open_folder(self, server_id: str, relative: str = "") -> None:
        server = self.get_server(server_id)
        path = safe_join(Path(server["path"]), relative)
        if path.is_file():
            path = path.parent
        os.startfile(path)  # type: ignore[attr-defined]


MANAGER = Manager()


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        return

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _error(self, exc: Exception, status: int = 400) -> None:
        self._json({"error": str(exc)}, status)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)
        try:
            if path == "/api/health":
                return self._json({"ok": True, "name": APP_NAME})
            if path == "/api/java":
                return self._json({"java": MANAGER.javas()})
            if path == "/api/servers":
                return self._json({"servers": MANAGER.list_servers()})
            match = re.fullmatch(r"/api/servers/([^/]+)/console", path)
            if match:
                since = int((query.get("since") or ["0"])[0])
                return self._json(MANAGER.runtime(match.group(1)).snapshot(since))
            match = re.fullmatch(r"/api/servers/([^/]+)/files", path)
            if match:
                rel = (query.get("path") or [""])[0]
                return self._json(MANAGER.list_files(match.group(1), rel))
            match = re.fullmatch(r"/api/servers/([^/]+)/file", path)
            if match:
                rel = (query.get("path") or [""])[0]
                return self._json(MANAGER.read_file(match.group(1), rel))
            if path == "/":
                self.path = "/index.html"
            return super().do_GET()
        except KeyError as exc:
            self._error(exc, 404)
        except Exception as exc:  # noqa: BLE001
            self._error(exc, 400)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            body = self._read_json()
            if path == "/api/dialog/folder":
                return self._json({"path": pick_path("folder")})
            if path == "/api/dialog/zip":
                return self._json({"path": pick_path("zip")})
            if path == "/api/dialog/java":
                return self._json({"path": pick_path("java")})
            if path == "/api/dialog/dest":
                return self._json({"path": pick_path("dest")})
            if path == "/api/servers/import":
                server = MANAGER.import_folder(body.get("path", ""), body.get("name"), bool(body.get("copy")))
                return self._json({"server": server})
            if path == "/api/servers/import-zip":
                server = MANAGER.import_zip(body.get("path", ""), body.get("dest"))
                return self._json({"server": server})
            match = re.fullmatch(r"/api/servers/([^/]+)/start", path)
            if match:
                return self._json({"server": MANAGER.start(match.group(1))})
            match = re.fullmatch(r"/api/servers/([^/]+)/stop", path)
            if match:
                return self._json({"server": MANAGER.stop(match.group(1), bool(body.get("force")))})
            match = re.fullmatch(r"/api/servers/([^/]+)/restart", path)
            if match:
                return self._json({"server": MANAGER.restart(match.group(1))})
            match = re.fullmatch(r"/api/servers/([^/]+)/command", path)
            if match:
                MANAGER.send_command(match.group(1), body.get("command", ""))
                return self._json({"ok": True})
            match = re.fullmatch(r"/api/servers/([^/]+)/eula", path)
            if match:
                return self._json({"server": MANAGER.accept_eula(match.group(1))})
            match = re.fullmatch(r"/api/servers/([^/]+)/open", path)
            if match:
                MANAGER.open_folder(match.group(1), body.get("path", ""))
                return self._json({"ok": True})
            self._json({"error": "Not found"}, 404)
        except PermissionError:
            self._json({"error": "eula_required"}, 409)
        except KeyError as exc:
            self._error(exc, 404)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._error(exc, 400)

    def do_PATCH(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            match = re.fullmatch(r"/api/servers/([^/]+)", path)
            if not match:
                return self._json({"error": "Not found"}, 404)
            server = MANAGER.update_server(match.group(1), self._read_json())
            return self._json({"server": server})
        except KeyError as exc:
            self._error(exc, 404)
        except Exception as exc:  # noqa: BLE001
            self._error(exc, 400)

    def do_PUT(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            match = re.fullmatch(r"/api/servers/([^/]+)/file", path)
            if not match:
                return self._json({"error": "Not found"}, 404)
            body = self._read_json()
            return self._json(MANAGER.write_file(match.group(1), body.get("path", ""), body.get("content", "")))
        except KeyError as exc:
            self._error(exc, 404)
        except Exception as exc:  # noqa: BLE001
            self._error(exc, 400)

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            match = re.fullmatch(r"/api/servers/([^/]+)", path)
            if not match:
                return self._json({"error": "Not found"}, 404)
            MANAGER.remove_server(match.group(1))
            return self._json({"ok": True})
        except KeyError as exc:
            self._error(exc, 404)
        except Exception as exc:  # noqa: BLE001
            self._error(exc, 400)


def open_window(url: str) -> None:
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    profile = DATA_DIR / "edge-profile"
    profile.mkdir(parents=True, exist_ok=True)
    for edge in edge_candidates:
        if edge.exists():
            subprocess.Popen(
                [
                    str(edge),
                    f"--app={url}",
                    f"--user-data-dir={profile}",
                    "--no-first-run",
                    "--disable-features=Translate",
                ],
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            return
    import webbrowser

    webbrowser.open(url)


def existing_url() -> str | None:
    if not PORT_PATH.exists():
        return None
    try:
        port = int(PORT_PATH.read_text(encoding="utf-8").strip())
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return f"http://127.0.0.1:{port}/"
    except (OSError, ValueError):
        return None


def main() -> None:
    ensure_dirs()
    running = existing_url()
    if running:
        if "--no-window" not in sys.argv:
            open_window(running)
        print(f"{APP_NAME} already running at {running}", flush=True)
        return
    port = find_free_port()
    PORT_PATH.write_text(str(port), encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"{APP_NAME} running at {url}", flush=True)
    if "--no-window" not in sys.argv:
        open_window(url)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for runtime in MANAGER.runtimes.values():
            if runtime.process and runtime.process.poll() is None:
                try:
                    MANAGER.stop(runtime.server_id)
                except Exception:
                    pass
        server.shutdown()
        try:
            PORT_PATH.unlink(missing_ok=True)
        except OSError:
            pass


if __name__ == "__main__":
    main()
