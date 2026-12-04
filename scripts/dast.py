"""Explicit, passive ZAP pass on a disposable LOCAL training stand; no active scan."""
import argparse
import http.cookiejar
import json
import re
import secrets
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from evidence import ROOT, command, save, source, timestamp


ZAP_IMAGE = "ghcr.io/zaproxy/zaproxy@sha256:d0fa70b1d435b883ed66ab97f8b50a5406dc75e9fbaeef80a8884293c8f9437c"
SCOPE = json.loads((ROOT / "zap" / "scope.json").read_text(encoding="utf-8"))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Browser:
    def __init__(self, base, role, records, secrets_seen, proxy=None):
        self.base, self.role, self.records, self.secrets_seen = base, role, records, secrets_seen
        self.cookies = http.cookiejar.CookieJar()
        self.proxy = proxy
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self.cookies), NoRedirect())

    def request(self, path, expected, data=None, marker=None, csrf=True, forbidden_marker=None):
        if not any(re.fullmatch(pattern, path) for pattern in SCOPE["paths"]):
            raise ValueError(f"Path outside the explicit scope: {path}")
        headers = {}
        if data is not None and csrf:
            token = next((c.value for c in self.cookies if c.name == "csrftoken"), "")
            headers["X-CSRFToken"] = token
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(self.base + path, data=body, headers=headers)
        if self.proxy:
            # Windows' <local> proxy bypass must not silently skip ZAP for "app".
            req.set_proxy(urllib.parse.urlsplit(self.proxy).netloc, "http")
        try:
            response = self.opener.open(req, timeout=30)
        except urllib.error.HTTPError as error:
            response = error
        text = response.read().decode("utf-8", errors="replace")
        self.secrets_seen.update(c.value for c in self.cookies)
        matched = (response.code == expected and (marker is None or marker in text)
                   and (forbidden_marker is None or forbidden_marker not in text))
        self.records.append({"role": self.role, "method": "POST" if data is not None else "GET",
                             "path": path, "status": response.code, "expected": expected,
                             "content_checked": marker is not None or forbidden_marker is not None,
                             "passed": matched})
        if not matched:
            raise AssertionError(f"{self.role} {req.method} {path}: {response.code}, expected {expected}; marker={marker!r}")
        return response.headers

    def login(self, username, password):
        self.request("/login/", 200)
        self.request("/login/", 302, {"username": username, "password": password})
        self.request("/account/", 200, marker=username)


def exercise_bookings(anon, owner, other, operator, fixture):
    # The car belongs to this run's fixture; the completed M3 rental released it.
    car_id = fixture["car_id"]
    start = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(hours=2)
    interval = {"start": start.strftime("%Y-%m-%dT%H:%M"),
                "end": (start + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")}
    search = "/bookings/search/?" + urllib.parse.urlencode(interval)
    create = f"/bookings/new/{car_id}/"
    anon.request("/bookings/search/", 302)
    anon.request(create, 302)
    owner.request("/bookings/search/", 200, marker="Найти свободный автомобиль")
    owner.request(search, 200, marker=create)
    owner.request(create + "?" + urllib.parse.urlencode(interval), 200,
                  marker="Подтвердить бронирование")
    operator.request(create, 403, interval)
    owner.request(create, 403, interval, csrf=False)
    owner.request(search, 200, marker=create)
    invalid = {"start": interval["end"], "end": interval["start"]}
    owner.request("/bookings/search/?" + urllib.parse.urlencode(invalid), 400)
    owner.request(create, 400, invalid)
    location = owner.request(create, 302, interval)["Location"]
    booking_id = int(re.fullmatch(r"/bookings/(\d+)/", location).group(1))
    cancel = location + "cancel/"
    owner.request(location, 200, marker="Активно")
    other.request(location, 404)
    other.request(cancel, 404)
    other.request(cancel, 404, {})
    operator.request(location, 403)
    owner.request(location, 200, marker="Активно")
    owner.request(create, 409, interval)
    owner.request(search, 200, forbidden_marker=create)
    owner.request(cancel, 200, marker="Отмена бронирования")
    owner.request(location, 200, marker="Активно")
    owner.request(cancel, 403, {}, csrf=False)
    owner.request(location, 200, marker="Активно")
    owner.request(cancel, 302, {})
    owner.request(location, 200, marker="Отменено")
    owner.request(cancel, 409, {})
    owner.request(search, 200, marker=create)
    # A new owner can reserve exactly the interval released by cancellation.
    replacement = other.request(create, 302, interval)["Location"]
    replacement_id = int(re.fullmatch(r"/bookings/(\d+)/", replacement).group(1))
    other.request(replacement, 200, marker="Активно")
    owner.request(replacement, 404)
    operator.request("/dispatcher/bookings/", 200, marker=f"№{replacement_id}")
    staff_cancel = f"/dispatcher/bookings/{replacement_id}/cancel/"
    owner.request(staff_cancel, 403, {"reason": "Подмена роли"})
    operator.request(staff_cancel, 200, marker="Служебная отмена")
    operator.request(staff_cancel, 400, {"reason": ""})
    other.request(replacement, 200, marker="Активно")
    operator.request(staff_cancel, 403, {"reason": "Проверка автомобиля"}, csrf=False)
    other.request(replacement, 200, marker="Активно")
    operator.request(staff_cancel, 302, {"reason": "Учебная проверка автомобиля"})
    other.request(replacement, 200, marker="Отменено")
    operator.request(staff_cancel, 409, {"reason": "Повтор"})


def exercise(base, fixture, password, proxy=None):
    records, secrets_seen = [], {password}
    anon = Browser(base, "anonymous", records, secrets_seen, proxy)
    anon.request("/", 200, marker="DrivePoint")
    anon.request("/health/", 200, marker='"ok"')
    anon.request("/account/", 302)
    anon.request("/dispatcher/", 302)
    anon.request("/bookings/", 302)
    owner = Browser(base, "client_a", records, secrets_seen, proxy)
    other = Browser(base, "client_b", records, secrets_seen, proxy)
    operator = Browser(base, "dispatcher", records, secrets_seen, proxy)
    for browser in [owner, other, operator]:
        browser.login(fixture["accounts"][browser.role], password)
    start = f'/bookings/{fixture["booking_id"]}/start/'
    owner.request("/bookings/", 200, marker="Мои бронирования")
    owner.request(start, 200)
    owner.request(start, 403, {}, csrf=False)
    other.request(start, 404)
    other.request(start, 404, {})
    owner.request("/dispatcher/", 403)
    location = owner.request(start, 302, {})["Location"]
    rental_id = int(re.fullmatch(r"/rentals/(\d+)/", location).group(1))
    detail, end, confirm = location, location + "return/", location + "confirm/"
    owner.request(start, 409, {})
    owner.request(detail, 200, marker="Аренда")
    other.request(detail, 404)
    other.request(end, 404, {"odometer": 1050})
    owner.request(confirm, 403, {"odometer": 1050, "car_status": "available", "reason": "Подмена"})
    operator.request(confirm, 200)
    operator.request(confirm, 409, {"odometer": 1050, "car_status": "available", "reason": "До возврата"})
    owner.request(end, 200)
    owner.request(end, 400, {"odometer": "1.5"})
    owner.request(end, 409, {"odometer": 999})
    owner.request(end, 403, {"odometer": 1050}, csrf=False)
    owner.request(end, 302, {"odometer": 1050})
    owner.request(end, 409, {"odometer": 1050})
    operator.request("/dispatcher/", 200, marker=f"№{rental_id}")
    operator.request(confirm, 200)
    operator.request(confirm, 400, {"odometer": 1050, "car_status": "available", "reason": ""})
    operator.request(confirm, 403, {"odometer": 1050, "car_status": "available", "reason": "Осмотр"}, csrf=False)
    operator.request(confirm, 302, {"odometer": 1050, "car_status": "available", "reason": "Учебный осмотр M3"})
    operator.request(confirm, 409, {"odometer": 1050, "car_status": "available", "reason": "Повтор"})
    operator.request(detail, 200, marker="Завершена")
    owner.request(detail, 200, marker="Завершена")
    exercise_bookings(anon, owner, other, operator, fixture)
    car_status = f'/dispatcher/cars/{fixture["car_id"]}/status/'
    anon.request(car_status, 302)
    owner.request(car_status, 403)
    operator.request(car_status, 200, marker="Состояние автомобиля")
    owner.request("/logout/", 302, {})
    owner.request("/account/", 302)
    return records, secrets_seen


def seed(compose):
    password = secrets.token_urlsafe(24)
    output = command(compose + ["exec", "-T", "app", "python", "manage.py", "seed_m3_demo", "--password-stdin"], input=password + "\n")
    return json.loads(output), password


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="drivepoint-m3")
    parser.add_argument("--output", default="reports/m3/dast")
    parser.add_argument("--port", type=int, default=18090)
    args = parser.parse_args()
    compose = ["docker", "compose", "-p", args.project]
    app_id = command(compose + ["ps", "-q", "app"])
    info = json.loads(command(["docker", "inspect", app_id]))[0]
    network = next(iter(info["NetworkSettings"]["Networks"]))
    name = "drivepoint-m3-zap-" + uuid.uuid4().hex[:8]
    base = "http://app:8000"
    api_base = f"http://127.0.0.1:{args.port}"
    api_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def api(route, **params):
        url = api_base + "/JSON/" + route + "/?" + urllib.parse.urlencode(params)
        # Docker maps host port to 8080; the special API host avoids proxying
        # an API request back to the container's nonexistent host-side port.
        request = urllib.request.Request(url, headers={"Host": "zap"})
        with api_opener.open(request, timeout=20) as response:
            return json.load(response)
    result = {"started_at": timestamp(), "source": source(), "app_image": info["Image"],
              "scanner_image": ZAP_IMAGE, "scope": SCOPE, "mode": "passive; explicit authenticated HTTP requests; no active scan"}
    output = Path(args.output)
    try:
        command(["docker", "run", "--detach", "--rm", "--name", name, "--network", network,
                 "-p", f"127.0.0.1:{args.port}:8080", ZAP_IMAGE, "zap.sh", "-daemon", "-host", "0.0.0.0",
                 "-port", "8080", "-silent", "-notel", "-config", "api.disablekey=true", "-config", "api.addrs.addr.name=.*",
                 "-config", "api.addrs.addr.regex=true", "-config", "autoupdate.checkOnStart=false"])
        deadline = time.monotonic() + 180
        while True:
            try:
                result["scanner_version"] = api("core/view/version")
                break
            except (OSError, ValueError):
                if time.monotonic() >= deadline:
                    raise TimeoutError("ZAP API did not become ready")
                time.sleep(2)
        fixture, password = seed(compose)
        coverage, secret_values = exercise(base, fixture, password, proxy=api_base)
        result["coverage"] = coverage
        result["proxied_messages"] = api("core/view/numberOfMessages", baseurl=base)
        result["observed_urls"] = api("core/view/urls", baseurl=base)
        if int(result["proxied_messages"]["numberOfMessages"]) < len(coverage):
            raise AssertionError("Not all HTTP checks passed through ZAP")
        deadline = time.monotonic() + 180
        while int(api("pscan/view/recordsToScan")["recordsToScan"]):
            if time.monotonic() >= deadline:
                raise TimeoutError("Passive scan has not completed")
            time.sleep(1)
        alerts = api("core/view/alerts", baseurl=base, start=0, count=10000)
        result["passive_rules"] = api("pscan/view/scanners")
        raw = json.dumps(alerts, ensure_ascii=False)
        for secret_value in sorted(secret_values, key=len, reverse=True):
            if secret_value:
                raw = raw.replace(secret_value, "[REDACTED]")
        save(output / "zap-alerts.json", json.loads(raw))
        result.update(status="passed", completed_at=timestamp(), alerts_count=len(alerts["alerts"]))
        save(output / "run.json", result)
        print(f"DAST complete: {len(coverage)} HTTP assertions; {len(alerts['alerts'])} passive alerts. Reports: {output}")
    except Exception as error:
        result.update(status="failed", completed_at=timestamp(), error=str(error))
        save(output / "run.json", result)
        raise
    finally:
        subprocess.run(["docker", "stop", "--time", "10", name], capture_output=True, timeout=30)


if __name__ == "__main__":
    main()
