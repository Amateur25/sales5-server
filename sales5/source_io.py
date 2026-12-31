"""Read-only fallback for Synology cloud files rejected by Python before hydration.

Use the installed Windows PowerShell/.NET file reader to request normal on-demand
file hydration. It reads the requested file only; it changes no provider settings.
"""
import json
import os
from pathlib import Path
import atexit
import queue
import shutil
import subprocess
import threading


_HASH_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
while ($null -ne ($requestLine = [Console]::ReadLine())) {
try {
    $request = $requestLine | ConvertFrom-Json
    $stream = [System.IO.File]::Open($request.path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
    try {
        $hasher = [System.Security.Cryptography.SHA256]::Create()
        try { $digest = $hasher.ComputeHash($stream) } finally { $hasher.Dispose() }
    } finally { $stream.Dispose() }
    $hex = [System.BitConverter]::ToString($digest).Replace('-', '').ToLowerInvariant()
    [Console]::WriteLine((@{ok=$true;sha256=$hex} | ConvertTo-Json -Compress))
} catch {
    [Console]::WriteLine((@{ok=$false;error=$_.Exception.Message} | ConvertTo-Json -Compress))
}
}
'''


class _Reader:
    def __init__(self):
        executable = shutil.which("pwsh") or shutil.which("powershell")
        if os.name != "nt" or not executable:
            raise OSError("Windows PowerShell reader unavailable")
        self.process = subprocess.Popen([executable, "-NoProfile", "-NonInteractive", "-Command", _HASH_SCRIPT],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW)
        self.responses = queue.Queue()
        threading.Thread(target=self._read_responses, daemon=True).start()

    def _read_responses(self):
        try:
            for line in self.process.stdout:
                self.responses.put(line)
        finally:
            self.responses.put(None)

    def read_hash(self, path):
        self.process.stdin.write(json.dumps({"path": str(Path(path).resolve())}, ensure_ascii=False) + "\n")
        self.process.stdin.flush()
        try:
            line = self.responses.get(timeout=180)
        except queue.Empty as exc:
            self.close()
            raise TimeoutError("Native cloud source read exceeded 180 seconds") from exc
        if line is None:
            raise OSError("Native source reader exited unexpectedly")
        try:
            payload = json.loads(line.lstrip("\ufeff"))
        except (UnicodeError, ValueError) as exc:
            raise OSError("Native source reader returned invalid output") from exc
        if not payload.get("ok"):
            raise OSError(payload.get("error", "Native source read failed"))
        return payload["sha256"]

    def close(self):
        if self.process.poll() is None:
            try:
                self.process.stdin.close()
                self.process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                self.process.kill()
                self.process.wait(timeout=2)


_local = threading.local()
_readers = []
_registry_lock = threading.Lock()


def native_hash(path):
    reader = getattr(_local, "reader", None)
    if reader is None or reader.process.poll() is not None:
        reader = _Reader()
        _local.reader = reader
        with _registry_lock:
            _readers.append(reader)
    return reader.read_hash(path)


def close_native_readers():
    with _registry_lock:
        readers, _readers[:] = list(_readers), []
    for reader in readers:
        reader.close()


atexit.register(close_native_readers)
