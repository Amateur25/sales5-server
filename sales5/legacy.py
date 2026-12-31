"""Safe, persistent conversion of legacy Word and PowerPoint files."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import uuid

from .source_io import native_hash


_TARGETS = {".doc": "docx", ".ppt": "pptx"}
_TIMEOUT_SECONDS = 120
_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}
_PROFILE_SESSION = uuid.uuid4().hex

_NATIVE_COPY_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
$request = [Console]::In.ReadToEnd() | ConvertFrom-Json
$inputStream = [System.IO.File]::Open($request.source, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
try {
    $outputStream = [System.IO.File]::Open($request.destination, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    try { $inputStream.CopyTo($outputStream) } finally { $outputStream.Dispose() }
} finally { $inputStream.Dispose() }
'''


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _find_converter() -> str | None:
    configured = os.environ.get("SALES5_LIBREOFFICE_PATH")
    if configured and Path(configured).is_file():
        return configured
    for command in ("soffice", "libreoffice"):
        found = shutil.which(command)
        if found:
            return found
    for location in (
        Path(r"C:\Program Files\LibreOffice\program\soffice.com"),
        Path(r"C:\Program Files\LibreOffice\program\soffice.exe"),
        Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.com"),
        Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"),
        Path(__file__).resolve().parents[1] / "data" / "tools" / "LibreOffice" / "program" / "soffice.com",
        Path(__file__).resolve().parents[1] / "data" / "tools" / "LibreOffice" / "program" / "soffice.exe",
    ):
        if location.is_file():
            return str(location)
    return None


def _profile_config(profile: Path) -> None:
    """Create an isolated profile that refuses macros and never refreshes links."""
    profile.mkdir(parents=True, exist_ok=True)
    registry = profile / "user" / "registrymodifications.xcu"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry" '
        'xmlns:xs="http://www.w3.org/2001/XMLSchema" '
        'xmlns:install="http://openoffice.org/2004/installation" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
        '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>'
        '<prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>'
        '<item oor:path="/org.openoffice.Office.Writer/Content/Update">'
        '<prop oor:name="Link" oor:op="fuse"><value>0</value></prop>'
        '<prop oor:name="Field" oor:op="fuse"><value>false</value></prop>'
        '<prop oor:name="Chart" oor:op="fuse"><value>false</value></prop></item>'
        '<item oor:path="/org.openoffice.Office.Calc/Content/Update">'
        '<prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item>'
        '</oor:items>',
        encoding="utf-8",
    )


def _valid_cache(output: Path, manifest: Path, source_hash: str, target: str) -> bool:
    try:
        record = json.loads(manifest.read_text(encoding="utf-8"))
        return (
            output.is_file()
            and record.get("source_sha256") == source_hash
            and record.get("target_format") == target
            and record.get("target_sha256") == _file_sha256(output)
        )
    except (OSError, ValueError, TypeError):
        return False


def _run_converter(command: list[str], *, check: bool, capture_output: bool, timeout: int, creationflags: int):
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=creationflags)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    check=False, capture_output=True, timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
        else:
            process.kill()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        raise
    completed = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    if check:
        completed.check_returncode()
    return completed


def convert_legacy(path: Path, cache_root: Path, source_sha256: str | None = None) -> Path:
    """Convert a ``.doc`` or ``.ppt`` into a verified hash-scoped cached file.

    Conversion runs on a temporary copy, in a private LibreOffice user profile,
    with macros and link refresh disabled. The original document is read only.
    """
    source = Path(path)
    if source.suffix.lower() not in _TARGETS:
        raise ValueError(f"Unsupported legacy Office extension: {source.suffix}")
    if not source.is_file():
        raise FileNotFoundError(source)

    try:
        actual_hash = _file_sha256(source)
    except OSError as exc:
        if os.name != "nt" or (exc.errno != 22 and getattr(exc, "winerror", None) != 395):
            raise
        actual_hash = native_hash(source)
    if source_sha256 is not None and actual_hash.lower() != source_sha256.lower():
        raise ValueError("Supplied source SHA256 does not match the file")
    source_hash = actual_hash
    if len(source_hash) != 64 or any(char not in "0123456789abcdef" for char in source_hash):
        raise ValueError("Invalid source SHA256")

    target = _TARGETS[source.suffix.lower()]
    destination_dir = Path(cache_root) / source_hash
    output = destination_dir / f"{source.stem}.{target}"
    manifest = destination_dir / "manifest.json"
    key = str((destination_dir / target).resolve()).casefold()
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.Lock())
    with lock:
        try:
            cached_name = json.loads(manifest.read_text(encoding="utf-8")).get("target_name")
            if isinstance(cached_name, str) and Path(cached_name).name == cached_name:
                cached_output = destination_dir / cached_name
                if _valid_cache(cached_output, manifest, source_hash, target):
                    return cached_output
        except (OSError, ValueError, TypeError):
            pass
        if _valid_cache(output, manifest, source_hash, target):
            return output

        converter = _find_converter()
        if not converter:
            raise FileNotFoundError("LibreOffice converter not found; set SALES5_LIBREOFFICE_PATH")
        destination_dir.mkdir(parents=True, exist_ok=True)
        temp_dir = destination_dir / f".convert-{uuid.uuid4().hex}"
        temp_dir.mkdir()
        try:
            isolated_profile = Path(cache_root) / ".profiles" / _PROFILE_SESSION / str(threading.get_ident())
            _profile_config(isolated_profile)
            input_copy = temp_dir / source.name
            try:
                shutil.copyfile(source, input_copy)
            except OSError as exc:
                if os.name != "nt" or (exc.errno != 22 and getattr(exc, "winerror", None) != 395):
                    raise
                powershell = shutil.which("pwsh") or shutil.which("powershell")
                if not powershell:
                    raise OSError("Windows native source copy is unavailable") from exc
                subprocess.run(
                    [powershell, "-NoProfile", "-NonInteractive", "-Command", _NATIVE_COPY_SCRIPT],
                    input=json.dumps({"source": str(source.resolve()), "destination": str(input_copy.resolve())}, ensure_ascii=False),
                    encoding="utf-8", check=True, capture_output=True, timeout=_TIMEOUT_SECONDS,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            if _file_sha256(input_copy) != source_hash:
                raise ValueError("Source changed while preparing the conversion copy")
            command = [
                converter,
                f"-env:UserInstallation={isolated_profile.resolve().as_uri()}",
                "--headless",
                "--norestore",
                "--nodefault",
                "--nofirststartwizard",
                "--nolockcheck",
                "--convert-to",
                target,
                "--outdir",
                str(temp_dir),
                str(input_copy),
            ]
            completed = _run_converter(
                command,
                check=True,
                capture_output=True,
                timeout=_TIMEOUT_SECONDS,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            converted = temp_dir / f"{source.stem}.{target}"
            if not converted.is_file() or converted.stat().st_size == 0:
                details = (completed.stderr or completed.stdout or b"").decode("utf-8", "replace")[-1000:]
                raise RuntimeError(f"LibreOffice did not produce {target}: {details}")
            output_hash = _file_sha256(converted)
            os.replace(converted, output)
            record = {
                "source_sha256": source_hash,
                "target_format": target,
                "target_sha256": output_hash,
                "target_name": output.name,
                "converter": str(Path(converter).resolve()),
            }
            manifest_temp = temp_dir / "manifest.json"
            manifest_temp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(manifest_temp, manifest)
            return output
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

