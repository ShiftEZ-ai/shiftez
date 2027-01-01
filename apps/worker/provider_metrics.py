"""One counter per delivery transport, independent of outbox state changes."""
from enum import StrEnum

import httpx

from apps.api import metrics


class Provider(StrEnum):
    SMTP = "smtp"
    MICROSOFT = "microsoft"
    WEB_PUSH = "web_push"

    def initialize(self):
        metrics.REGISTRY.inc("worker_provider_failures", 0, {"provider": self.value})

    def failed(self):
        metrics.REGISTRY.inc("worker_provider_failures", labels={"provider": self.value})

    def http_error(self, error):
        if isinstance(error, (httpx.LocalProtocolError, httpx.UnsupportedProtocol, httpx.PoolTimeout)):
            return
        if isinstance(error, (OSError, httpx.HTTPError)):
            self.failed()
