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

import ssl

from requests.adapters import HTTPAdapter
from urllib3.util.ssl_ import create_urllib3_context  # pylint: disable=import-error


class RelaxedX509HTTPAdapter(HTTPAdapter):
    """
    HTTPAdapter that verifies certificates without `VERIFY_X509_STRICT`
    Useful for some Kubernetes clusters (for example EKS) that lack key identifiers.
    """

    def __init__(self, *args, **kwargs):
        # Created first because the base class calls `init_poolmanager`. Not shared since urllib3 mutates it.
        self._relaxed_ssl_context = create_urllib3_context()
        self._relaxed_ssl_context.verify_flags &= ~ssl.VERIFY_X509_STRICT
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = self._relaxed_ssl_context
        super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        # requests uses a separate ProxyManager, which ignores the pool manager's context, when a proxy is set.
        proxy_kwargs["ssl_context"] = self._relaxed_ssl_context
        return super().proxy_manager_for(proxy, **proxy_kwargs)
