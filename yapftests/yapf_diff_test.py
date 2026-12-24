# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Tests for the yapf-diff command-line tool."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which('git'), 'Git is required to generate diffs')
class YapfDiffTest(unittest.TestCase):

  def _RunDiff(self, before, after, expected, header):
    with tempfile.TemporaryDirectory() as directory:
      source = Path(directory) / 'sample.py'
      subprocess.run(['git', 'init', '-q'], cwd=directory, check=True)
      source.write_bytes(before.encode('utf-8'))
      subprocess.run(['git', '-c', 'core.autocrlf=false', 'add', 'sample.py'],
                     cwd=directory,
                     check=True)
      source.write_bytes(after.encode('utf-8'))
      diff = subprocess.check_output([
          'git', 'diff', '--no-ext-diff', '--no-color', '-U0', '--', 'sample.py'
      ],
                                     cwd=directory)
      self.assertIn(header.encode('utf-8'), diff)
      subprocess.run(['yapf-diff', '-i', '--style', 'pep8'],
                     input=diff,
                     cwd=directory,
                     check=True)
      self.assertEqual(source.read_text(encoding='utf-8'), expected)

  def testHunkContextWithPlusDigits(self):
    for default in ('+1', '"UTC+05:30"', '1'):
      with self.subTest(default=default):
        signature = 'def compute(offset={}):\n'.format(default)
        self._RunDiff(signature + '    return offset\n',
                      signature + '    return offset+2\n',
                      signature + '    return offset + 2\n',
                      '@@ -2 +2 @@ ' + signature.rstrip())

  def testHunkContextWithLineCount(self):
    signature = 'def compute(offset=+1):\n'
    self._RunDiff(signature + '    x = 1\n    return x\n',
                  signature + '    x=2\n    return x+1\n',
                  signature + '    x = 2\n    return x + 1\n',
                  '@@ -2,2 +2,2 @@ ' + signature.rstrip())

  def testDeletionOnlyHunkWithContext(self):
    signature = 'def compute(offset = +1):\n'
    after = signature + '    return offset\n'
    self._RunDiff(signature + '    x = 1\n    return offset\n', after, after,
                  '@@ -2 +1,0 @@ ' + signature.rstrip())
