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


from scalyr_agent import ssl_util
from scalyr_agent.test_base import ScalyrTestCase
from tests.unit.helpers.tls_server import CA_FILE, UNRELATED_CA_FILE, start_tls_server

# NOTE: `scalyr_agent` has to be imported first, it puts the vendored third_party packages on sys.path.
import requests


class RelaxedX509HTTPAdapterTest(ScalyrTestCase):
    @staticmethod
    def _session():
        session = requests.Session()
        session.mount("https://", ssl_util.RelaxedX509HTTPAdapter())
        return session

    def test_proxy_manager_uses_relaxed_context(self):
        adapter = ssl_util.RelaxedX509HTTPAdapter()
        manager = adapter.proxy_manager_for("http://127.0.0.1:3128")
        self.assertIs(
            manager.connection_pool_kw["ssl_context"], adapter._relaxed_ssl_context
        )

    def test_accepts_cert_without_key_identifiers(self):
        url = start_tls_server(self).url
        response = self._session().get(url, verify=CA_FILE, timeout=5)
        self.assertEqual(response.status_code, 200)

    def test_rejects_untrusted_ca(self):
        url = start_tls_server(self).url
        with self.assertRaises(requests.exceptions.SSLError):
            self._session().get(url, verify=UNRELATED_CA_FILE, timeout=5)

    def test_rejects_hostname_mismatch(self):
        url = start_tls_server(self).url.replace("localhost", "127.0.0.1")
        with self.assertRaises(requests.exceptions.SSLError):
            self._session().get(url, verify=CA_FILE, timeout=5)
