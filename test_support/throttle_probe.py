"""Отдельный процесс DRF для проверки общей квоты на Redis runner."""

import json
import os
import sys
from unittest.mock import patch

from test_support import isolation


def main():
    configuration = json.loads(sys.stdin.readline())
    environment = isolation.TemporaryServices()
    environment.nonce = configuration["nonce"]
    environment.password = configuration["password"]
    environment.ports = configuration["ports"]
    environment.network_id = configuration["network_id"]
    environment.containers = configuration["containers"]
    environment.verify()
    isolation._active_environment = environment
    try:
        with (
            patch.dict(os.environ, environment.environment()),
            patch("dotenv.load_dotenv", return_value=False),
            isolation.guard_connections(),
        ):
            import django

            django.setup()
            environment.validate_settings()
            from rest_framework.test import APIClient
            from rest_framework.throttling import SimpleRateThrottle

            SimpleRateThrottle.timer = staticmethod(lambda: 1_000_000.0)
            client = APIClient()
            for line in sys.stdin:
                address = json.loads(line)
                response = client.get(
                    "/api/v1/", REMOTE_ADDR=address, HTTP_HOST="localhost"
                )
                print(
                    json.dumps({"pid": os.getpid(), "status": response.status_code}),
                    flush=True,
                )
    finally:
        isolation._active_environment = None


if __name__ == "__main__":
    main()
