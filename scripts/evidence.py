"""Versioned metadata shared by reproducible M3 checks; never reads .env."""
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def command(args, *, cwd=ROOT, timeout=300, env=None, input=None):
    result = subprocess.run(args, cwd=cwd, env=env, input=input, text=True,
                            capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(args)}\n{result.stdout}\n{result.stderr}")
    return result.stdout.strip()


def source(root=ROOT):
    paths = [root / name for name in ["Dockerfile", "compose.yaml", "requirements.txt", "requirements.in", "requirements-security.txt", ".dockerignore", ".gitleaks.toml"]]
    for folder in ["fleet", "config", "scripts", "zap", ".github"]:
        paths.extend(p for p in (root / folder).rglob("*") if p.is_file()
                     and p.suffix in [".py", ".html", ".json", ".yml", ".yaml"])
    paths.append(root / "manage.py")
    manifest = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
                for p in sorted(set(paths)) if p.is_file()}
    fingerprint = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    return {"commit": command(["git", "rev-parse", "HEAD"], cwd=root),
            "working_tree": command(["git", "status", "--porcelain"], cwd=root).splitlines(),
            "source_sha256": fingerprint, "hash_normalization": "text line endings normalized to LF", "files": manifest}


def save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def timestamp():
    return datetime.now(timezone.utc).isoformat()
