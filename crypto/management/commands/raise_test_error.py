from contextlib import suppress

import sentry_sdk
from django.core.management.base import BaseCommand

from crypto.sentry import FLUSH_TIMEOUT, TEST_MESSAGE, capture_error


class Command(BaseCommand):
    help = "Создать контролируемое исключение для проверки Sentry."
    requires_system_checks = []

    def handle(self, *args, **options):
        try:
            raise RuntimeError(TEST_MESSAGE)
        except RuntimeError as exc:
            capture_error(exc)
            if sentry_sdk.is_initialized():
                with suppress(Exception):
                    sentry_sdk.flush(timeout=FLUSH_TIMEOUT)
            raise
