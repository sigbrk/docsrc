"""Use the host's existing certificate authority, not an interpreter bundle.

A per-connection SSLContext keeps the normal certificate and hostname checks
and avoids process-wide monkeypatches to ssl. No fallback to unverified TLS.
"""
from __future__ import annotations

import os
import ssl

import truststore


def tls_context() -> truststore.SSLContext:
    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # Explicit operator-supplied CA locations remain usable in addition to
    # the operating system trust store. Ordinary installations need neither.
    cafile = os.environ.get("SSL_CERT_FILE") or None
    capath = os.environ.get("SSL_CERT_DIR") or None
    if cafile or capath:
        context.load_verify_locations(cafile=cafile, capath=capath)
    return context
