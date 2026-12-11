"""Check the existing stand, or reproduce it from a clean Git archive with a new DB."""
import argparse
import io
import json
import os
import secrets
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path

from dast import exercise, seed
from evidence import ROOT, command, save, source, timestamp


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="drivepoint-m3")
    parser.add_argument("--output", default="reports/m3/verification.json")
    parser.add_argument("--clean", action="store_true", help="Build committed HEAD in a temporary directory with an empty PostgreSQL volume")
    args = parser.parse_args()
    result = {"started_at": timestamp(), "source": source(), "clean_archive": args.clean, "checks": []}
    temp = None
    compose = ["docker", "compose", "-p", args.project]
    try:
        if args.clean:
            if result["source"]["working_tree"]:
                # Documents may be changing, but the tested archive is committed HEAD.
                result["archive_note"] = "Uncommitted files are excluded; testing the recorded commit only."
            temp = tempfile.TemporaryDirectory(prefix="drivepoint-m3-clean-")
            archive = subprocess.check_output(["git", "archive", "HEAD"], cwd=ROOT)
            result["archive_sha256"] = __import__("hashlib").sha256(archive).hexdigest()
            with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
                bundle.extractall(temp.name, filter="data")
            project = "drivepoint-m3-clean-" + uuid.uuid4().hex[:8]
            compose = ["docker", "compose", "-f", str(Path(temp.name) / "compose.yaml"), "-p", project]
            os.environ.update(DJANGO_SECRET_KEY=secrets.token_urlsafe(48), DB_PASSWORD=secrets.token_urlsafe(32),
                              DRIVEPOINT_HTTP_PORT="18083", DRIVEPOINT_DB_PORT="15433")
            result["project"] = project
            command(compose + ["up", "--build", "-d", "--wait", "--wait-timeout", "180"], timeout=600)
        def check(label, args):
            completed = subprocess.run(compose + args, cwd=ROOT, text=True, capture_output=True,
                                       encoding="utf-8", errors="replace", timeout=300)
            result["checks"].append({"label": label, "command": args, "exit_code": completed.returncode,
                                      "stdout": completed.stdout, "stderr": completed.stderr})
            save(args_output, result)
            if completed.returncode:
                raise RuntimeError(f"{label} failed; see saved result")
        args_output = args.output
        check("Django system check", ["exec", "-T", "app", "python", "manage.py", "check"])
        check("Migration consistency", ["exec", "-T", "app", "python", "manage.py", "makemigrations", "--check", "--dry-run"])
        check("PostgreSQL tests", ["exec", "-T", "app", "python", "manage.py", "test", "fleet", "-v", "2"])
        app_id = command(compose + ["ps", "-q", "app"])
        info = json.loads(command(["docker", "inspect", app_id]))[0]
        result["app_image"] = info["Image"]
        result["postgres_version"] = command(compose + ["exec", "-T", "db", "psql", "-U", "drivepoint", "-d", "drivepoint", "-Atc", "SHOW server_version"])
        result["runtime_versions"] = command(compose + ["exec", "-T", "app", "python", "-c", "import sys,django; print(sys.version); print(django.get_version())"])
        fixture, password = seed(compose)
        published = command(compose + ["port", "app", "8000"])
        port = int(published.rsplit(":", 1)[-1])
        result["http_checks"], _ = exercise(f"http://127.0.0.1:{port}", fixture, password)
        result.update(status="passed", completed_at=timestamp())
        print(f"M3 verification passed; clean archive={args.clean}; {len(result['http_checks'])} HTTP assertions. Report: {args.output}")
    except Exception as error:
        result.update(status="failed", completed_at=timestamp(), error=str(error))
        raise
    finally:
        save(args.output, result)
        if temp:
            subprocess.run(compose + ["down", "--volumes"], capture_output=True, timeout=60)
            temp.cleanup()


if __name__ == "__main__":
    main()
