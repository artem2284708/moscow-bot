"""HTTPS sessions that use the system trust store for the configured hosts."""
import ssl

import requests
from requests.adapters import HTTPAdapter
from truststore import SSLContext


class SystemTrustAdapter(HTTPAdapter):
    def __init__(self):
        self.ssl_context = SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        super().__init__()

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host, tls = super().build_connection_pool_key_attributes(request, verify, cert)
        if verify is True:
            tls["ssl_context"] = self.ssl_context
        return host, tls


def create_https_session(*origins):
    session = requests.Session()
    adapter = SystemTrustAdapter()
    for origin in origins:
        session.mount(origin, adapter)
    return session
