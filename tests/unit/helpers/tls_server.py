# Copyright 2014-2026 Scalyr Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""
Local HTTPS server for tests, using the `k8s_style_*` fixtures: a CA without a Subject Key Identifier that signed a
server cert (valid for `localhost`) without an Authority Key Identifier, like on some EKS clusters.
"""

import collections
import http.server
import os
import ssl
import threading

import mock

from scalyr_agent.ssl_util import RelaxedX509HTTPAdapter

FIXTURES = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fixtures", "certs"
)
CA_FILE = os.path.join(FIXTURES, "k8s_style_ca_no_ski.crt")
UNRELATED_CA_FILE = os.path.join(FIXTURES, "ca_certs.crt")


ReceivedRequest = collections.namedtuple("ReceivedRequest", ["path", "headers"])
TlsServer = collections.namedtuple("TlsServer", ["url", "requests"])


def start_tls_server(test_case, body=b"{}", content_type="application/json"):
    """
    Starts an HTTPS server that answers every GET with `body` until the test ends.
    Returns its `https://localhost:<port>` url and the list of requests it received.
    """
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args, **kwargs):
            pass

        def do_GET(self):
            received.append(ReceivedRequest(self.path, dict(self.headers)))
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(
        os.path.join(FIXTURES, "k8s_style_server_no_aki.crt"),
        os.path.join(FIXTURES, "k8s_style_server_no_aki.key"),
    )
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever)
    thread.daemon = True
    thread.start()

    def stop():
        server.shutdown()
        server.server_close()

    test_case.addCleanup(stop)

    env_patch = mock.patch.dict(
        os.environ, {"NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1"}
    )
    env_patch.start()
    test_case.addCleanup(env_patch.stop)

    return TlsServer("https://localhost:%d" % server.server_address[1], received)


def spy_on_relaxed_adapter():
    """Patches `RelaxedX509HTTPAdapter.send` to count the requests using it."""
    return mock.patch.object(
        RelaxedX509HTTPAdapter,
        "send",
        autospec=True,
        side_effect=RelaxedX509HTTPAdapter.send,
    )
