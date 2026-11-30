# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

import subprocess
import sys

from oslotest import base


class OsloServiceBackendTestCase(base.BaseTestCase):
    """Check which oslo.service backend Designate selects.

    The backend is process wide and cannot be changed once it has been
    selected, so every case runs in a fresh interpreter.
    """

    def _run(self, script):
        result = subprocess.run(
            [sys.executable, '-c', script],
            capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        return result.stdout.strip()

    def test_threading_backend_is_default(self):
        out = self._run(
            'import designate\n'
            'from oslo_service import backend\n'
            'backend.get_backend()\n'
            'print(backend.get_backend_type().value)\n')
        self.assertEqual('threading', out)

    def test_importing_oslo_messaging_keeps_threading_backend(self):
        out = self._run(
            'import designate\n'
            'import oslo_messaging\n'
            'from oslo_service import backend\n'
            'backend.get_backend()\n'
            'print(backend.get_backend_type().value)\n')
        self.assertEqual('threading', out)

    def test_explicit_backend_is_not_replaced(self):
        out = self._run(
            'from oslo_service import backend\n'
            'backend.init_backend(backend.BackendType.THREADING)\n'
            'import designate\n'
            'print(backend.get_backend_type().value)\n')
        self.assertEqual('threading', out)
