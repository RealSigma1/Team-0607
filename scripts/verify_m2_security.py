"""Collect SAST, dependency audit and an SBOM from a separate application environment."""
import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

from evidence import ROOT, save, source, timestamp


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def inventory_difference(expected, actual):
    """The application venv has no build tools; every installed package is checked."""
    actual = {canonical(k): v for k, v in actual.items()}
    return {
        "missing": sorted(set(expected) - set(actual)),
        "unexpected": sorted(set(actual) - set(expected)),
        "version_mismatch": {k: {"expected": expected[k], "actual": actual[k]}
                             for k in expected.keys() & actual.keys() if expected[k] != actual[k]},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool-python", required=True, help="Python from the security tools venv")
    parser.add_argument("--app-python", required=True, help="Python from a venv containing only requirements.txt")
    parser.add_argument("--output", default="reports/m2/security")
    args = parser.parse_args()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    # Keep the venv executable path: resolving its symlink would select system Python.
    tool_python = str(Path(args.tool_python).absolute())
    app_python = str(Path(args.app_python).absolute())
    result = {
        "started_at": timestamp(), "source": source(), "commands": [],
        "scope": {
            "sast": "fleet/, config/, manage.py; test files and migrations excluded",
            "sca": "all pinned runtime requirements; PyPI vulnerability service",
            "sbom": "installed packages in the separate application venv; not an image SBOM",
            "inventory": "exact requirements.txt package names and versions; application venv without pip/build tools",
        },
        "limitations": [
            "Bandit rules do not prove authorization or PostgreSQL concurrency properties.",
            "An empty audit is limited to known advisories available at scan time.",
            "The application environment SBOM does not include container OS packages.",
            "This check does not replace secret scanning, image scanning or DAST.",
        ],
    }
    result["input_hashes"] = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                              for name in ("requirements.txt", "requirements-security.txt")}

    def run(label, command, report=None):
        record = {"label": label, "command": command, "started_at": timestamp()}
        if report:
            report.unlink(missing_ok=True)
        try:
            completed = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                                       encoding="utf-8", errors="replace", timeout=600)
            record.update(exit_code=completed.returncode, stdout=completed.stdout, stderr=completed.stderr)
        except (OSError, subprocess.TimeoutExpired) as error:
            record.update(exit_code=-1, error=str(error))
        if report:
            record["report"] = report.name
            if report.is_file():
                record["report_sha256"] = hashlib.sha256(report.read_bytes()).hexdigest()
        result["commands"].append(record)
        save(output / "run.json", result)
        return record

    try:
        versions = run("Tool versions", [tool_python, "-c",
            "import json,sys; from importlib.metadata import version; "
            "print(json.dumps({'python':sys.version, **{n:version(n) for n in "
            "('bandit','pip-audit','cyclonedx-bom')}}))"])
        if versions["exit_code"]:
            raise RuntimeError("Security tools are unavailable; see run.json")
        result["tool_versions"] = json.loads(versions["stdout"])
        result["application_python"] = run("Application Python version", [app_python, "-VV"])["stdout"].strip()
        inventory = run("Application inventory", [app_python, "-c",
            "import json,sys; from importlib.metadata import distributions; "
            "print(json.dumps([{'name': d.metadata['Name'], 'version': d.version} for d in distributions()]))"])
        if inventory["exit_code"]:
            raise RuntimeError("Application inventory failed; see run.json")
        packages = json.loads(inventory["stdout"])
        save(output / "installed.json", packages)
        expected = {}
        for line in (ROOT / "requirements.txt").read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, version = line.split("==")
            expected[canonical(name)] = version
        actual = {canonical(p["name"]): p["version"] for p in packages}
        difference = inventory_difference(expected, actual)
        # The policy must detect both an extra component and a changed version.
        extra = inventory_difference(expected, {**actual, "unexpected-component": "1.0"})
        altered = inventory_difference(expected, {**actual, "django": "0.0"})
        result["inventory"] = {"expected": expected, "difference": difference,
                               "policy_negative_checks": bool(extra["unexpected"] and altered["version_mismatch"])}
        save(output / "inventory-check.json", result["inventory"])
        sast = run("Bandit SAST", [tool_python, "-m", "bandit", "-r", "fleet", "config", "manage.py",
            "-x", "fleet/tests.py,fleet/test_*.py,fleet/migrations,config/test_settings.py",
            "-f", "json", "-o", str(output / "sast.json")], output / "sast.json")
        audit = run("pip-audit SCA", [tool_python, "-m", "pip_audit", "-r", "requirements.txt",
            "--no-deps", "--disable-pip", "--progress-spinner", "off", "--vulnerability-service", "pypi",
            "-f", "json", "-o", str(output / "sca.json")], output / "sca.json")
        project = output / "sbom-project.toml"
        project.write_text('[project]\nname = "DrivePoint"\nversion = "0.0.0+git.'
                           + result["source"]["commit"] + '"\ndependencies = '
                           + json.dumps([f"{name}=={version}" for name, version in expected.items()])
                           + "\n", encoding="utf-8")
        sbom = run("CycloneDX application SBOM", [tool_python, "-m", "cyclonedx_py", "environment", app_python,
            "--pyproject", str(project), "--output-reproducible", "--of", "JSON", "-o", str(output / "application.cdx.json")], output / "application.cdx.json")
        result["status"] = "passed" if (
            all(item["exit_code"] == 0 for item in (sast, audit, sbom))
            and all(item.get("report_sha256") for item in (sast, audit, sbom))
            and not any(difference.values()) and result["inventory"]["policy_negative_checks"]
        ) else "failed"
    except (RuntimeError, ValueError, KeyError) as error:
        result.update(status="failed", error=str(error))
    finally:
        result["completed_at"] = timestamp()
        save(output / "run.json", result)
    print(f"M2 security checks: {result['status']}; reports: {output}")
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
