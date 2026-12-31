"""Persistent offline Tesseract.js worker and content-addressed local runtime."""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import threading
import time
import uuid


def runtime_path():
    return Path(os.environ.get("SALES5_TESSERACT_CONFIG", Path(__file__).resolve().parents[1] / "data" / "tools" / "tesseract-runtime.json")).resolve()


def _hash(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


@lru_cache(maxsize=4)
def runtime_identity(config_path, config_sha):
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    modules = Path(config["module_root"])
    identities = {"backend": "tesseract.js", "config_sha256": config_sha, "languages": config["languages"], "settings": config}
    for package in ("tesseract.js", "tesseract.js-core"):
        package_root = modules / package
        identities[package] = json.loads((package_root / "package.json").read_text(encoding="utf-8"))["version"]
        identities[package + "_assets"] = {str(p.relative_to(package_root)): _hash(p) for p in sorted(package_root.rglob("*")) if p.is_file() and p.suffix in {".js", ".wasm", ".json"} and "node_modules" not in p.relative_to(package_root).parts}
    identities["worker_sha256"] = _hash(Path(__file__).with_name("tesseract_worker.cjs"))
    identities["node_sha256"] = _hash(config["node_executable"])
    identities["node_version"] = subprocess.check_output([config["node_executable"], "--version"], text=True, timeout=15).strip()
    expected = {m["language"]: m for m in config.get("model_provenance", [])}
    models = []
    for language in config["languages"].split("+"):
        model = Path(config["lang_path"]) / f"{language}.traineddata"
        sha = _hash(model)
        if language not in expected or sha != expected[language]["sha256"]:
            raise ValueError(f"Tesseract model provenance mismatch: {language}")
        models.append({"language": language, "sha256": sha, "bytes": model.stat().st_size, "url": expected[language]["url"]})
    identities["models"] = models
    return identities


_identity_lock = threading.Lock()


def identity():
    config_path = runtime_path()
    with _identity_lock:
        return runtime_identity(str(config_path), _hash(config_path))


class TesseractWorker:
    def __init__(self):
        config_path = runtime_path()
        self.config = json.loads(config_path.read_text(encoding="utf-8"))
        self.temp_dir = Path(self.config["temp_dir"])
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        options = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        self.process = subprocess.Popen([self.config["node_executable"], str(Path(__file__).with_name("tesseract_worker.cjs")), str(config_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", bufsize=1, **options)
        self.replies = queue.Queue()
        self._closed = False
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    self.replies.put(json.loads(line))
                except ValueError:
                    self.replies.put({"error": "Tesseract worker returned invalid JSON"})
        finally:
            self.replies.put({"error": "Tesseract worker exited unexpectedly"})

    def is_alive(self):
        return self.process.poll() is None and not self._closed

    def call(self, image, *, timeout):
        from PIL import Image
        temporary = self.temp_dir / (uuid.uuid4().hex + ".png")
        started = time.monotonic()
        request_id = uuid.uuid4().hex
        try:
            Image.fromarray(image).save(temporary, compress_level=1)
            self.process.stdin.write(json.dumps({"id": request_id, "image": str(temporary)}, ensure_ascii=False) + "\n")
            self.process.stdin.flush()
            try:
                response = self.replies.get(timeout=max(0.001, timeout - (time.monotonic() - started)))
            except queue.Empty as exc:
                try:
                    self.close()
                except (OSError, subprocess.SubprocessError) as cleanup_exc:
                    raise TimeoutError(f"Tesseract OCR page deadline exceeded; worker cleanup failed and remains retryable: {cleanup_exc}") from cleanup_exc
                raise TimeoutError("Tesseract OCR page deadline exceeded; process tree terminated; page remains retryable") from exc
            if response.get("error"):
                raise RuntimeError(response["error"])
            if response.get("id") != request_id:
                self.close()
                raise RuntimeError("Tesseract worker response identity mismatch")
            return response["results"], response["timings"]
        finally:
            temporary.unlink(missing_ok=True)

    def close(self):
        if self._closed:
            return
        if self.process.poll() is None:
            if os.name == "nt":
                try:
                    result = subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"], capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
                    tree_killed = result.returncode == 0
                except (OSError, subprocess.SubprocessError):
                    tree_killed = False
                if not tree_killed and self.process.poll() is None:
                    # The bundled Tesseract engine uses worker_threads inside
                    # this owned Node process. TerminateProcess also terminates
                    # those threads when taskkill itself hangs or fails.
                    self.process.kill()
            else:
                os.killpg(self.process.pid, signal.SIGKILL)
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        for stream in (self.process.stdin, self.process.stdout):
            if stream:
                stream.close()
        # Any failed process/stream cleanup leaves close() retryable. A worker
        # is permanently closed only after exit was confirmed and pipes closed.
        self._closed = True
