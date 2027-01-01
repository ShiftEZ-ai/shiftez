"""Resource lifetime for outbound notifications."""
from contextlib import ExitStack, contextmanager
import logging

log = logging.getLogger("rota.delivery")


@contextmanager
def delivery_resources(provider):
    """Close all streams and clients without replacing a send result or exception."""
    resources = ExitStack()
    try:
        yield resources
    finally:
        try:
            # ExitStack still closes the client if closing its response stream fails.
            resources.close()
        except Exception:
            # Even a QUIT reply or a transport exception can contain private data.
            log.warning("delivery_cleanup_failed", extra={"provider": provider})
