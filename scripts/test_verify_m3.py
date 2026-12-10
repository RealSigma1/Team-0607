import json
import os
import subprocess
import unittest
from unittest.mock import patch

import verify_m3


class StandAddressTests(unittest.TestCase):
    def test_http_checks_use_the_port_published_by_compose(self):
        compose = ["docker", "compose", "-p", "test-stand"]
        fixture = {"accounts": {}, "booking_id": 1}

        def output(args):
            if args == compose + ["ps", "-q", "app"]:
                return "test-container"
            if args == ["docker", "inspect", "test-container"]:
                return json.dumps([{"Image": "test-image"}])
            if args == compose + ["port", "app", "8000"]:
                return "127.0.0.1:18084"
            return "test-version"

        for host_port in [None, "18085"]:
            with self.subTest(host_environment_port=host_port), patch.dict(os.environ):
                os.environ.pop("DRIVEPOINT_HTTP_PORT", None)
                if host_port is not None:
                    os.environ["DRIVEPOINT_HTTP_PORT"] = host_port
                with patch.object(verify_m3, "source", return_value={}), \
                        patch("builtins.print"), \
                        patch.object(verify_m3, "save"), \
                        patch.object(verify_m3, "seed", return_value=(fixture, "test-password")), \
                        patch.object(verify_m3, "command", side_effect=output), \
                        patch.object(verify_m3.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                        patch.object(verify_m3, "exercise", return_value=([], set())) as exercise, \
                        patch("sys.argv", ["verify_m3.py", "--project", "test-stand"]):
                    verify_m3.main()
                exercise.assert_called_once_with("http://127.0.0.1:18084", fixture, "test-password")


if __name__ == "__main__":
    unittest.main()
