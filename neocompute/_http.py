"""TLS for the provider APIs neocompute calls with the standard library.

Python from python.org on macOS ships without access to the system's
certificates, so ``urllib`` fails with ``CERTIFICATE_VERIFY_FAILED`` until
someone runs ``Install Certificates.command``. Trusting certifi's bundle as
well as the system's fixes that without weakening verification: anything
the system trusts (a corporate CA, say) is still trusted.
"""

from __future__ import annotations

import functools
import ssl


@functools.cache
def ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    try:
        import certifi
    except ImportError:
        return context
    context.load_verify_locations(cafile=certifi.where())
    return context
