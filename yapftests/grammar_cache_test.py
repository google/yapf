# Copyright 2015 Google Inc. All Rights Reserved.
#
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
"""Grammar cache entries must follow the contents, not checkout timestamps."""

import os
import pickle
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import yapf_third_party

import yapf
from yapf.pytree import pytree_utils

from yapftests import yapf_test_helper

# Import YAPF before its vendored driver, which imports YAPF itself.
driver = pytree_utils.driver


class GrammarCacheTest(yapf_test_helper.YAPFTest):

  def testDifferentCheckoutsWithSameBasenameAndTimestamp(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      cache = root / 'cache'
      with mock.patch.object(driver, 'user_cache_dir', return_value=str(cache)):
        grammars = []
        for i, keyword in enumerate(('first', 'second', 'first')):
          source = root / str(i) / 'Grammar.txt'
          source.parent.mkdir()
          source.write_text("start: '%s' NEWLINE ENDMARKER\n" % keyword)
          os.utime(str(source), (1, 1))
          grammars.append(driver.load_grammar(str(source)))
        self.assertIn('first', grammars[0].keywords)
        self.assertIn('second', grammars[1].keywords)
        self.assertNotIn('first', grammars[1].keywords)
        self.assertIn('first', grammars[2].keywords)
        self.assertEqual(2, len(list(cache.glob('*.pickle'))))

  def testSourceChangesWithPreservedTimestamp(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      source = root / 'Grammar.txt'
      with mock.patch.object(driver, 'user_cache_dir', return_value=str(root)):
        for keyword in ('before', 'after'):
          source.write_text("start: '%s' NEWLINE ENDMARKER\n" % keyword)
          os.utime(str(source), (1, 1))
          grammar = driver.load_grammar(str(source))
          self.assertIn(keyword, grammar.keywords)

  def testPackageSourceIsAlsoFingerprintIsolated(self):
    with tempfile.TemporaryDirectory() as directory:
      with mock.patch.object(driver, 'user_cache_dir', return_value=directory):
        for keyword in ('first', 'second'):
          source = ("start: '%s' NEWLINE ENDMARKER\n" % keyword).encode()
          with mock.patch.object(
              driver.pkgutil, 'get_data', return_value=source):
            grammar = driver.load_grammar(
                os.path.join(directory, 'missing.txt'))
          self.assertIn(keyword, grammar.keywords)

  def testExplicitCacheAndForceStillWork(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      source = root / 'Grammar.txt'
      target = root / 'explicit.pickle'
      source.write_text("start: 'original' NEWLINE ENDMARKER\n")
      driver.load_grammar(str(source), gp=str(target))
      self.assertTrue(target.is_file())
      source.write_text("start: 'changed' NEWLINE ENDMARKER\n")
      grammar = driver.load_grammar(str(source), gp=str(target), force=True)
      self.assertIn('changed', grammar.keywords)

  def testTemporaryFileIsClosedBeforeItIsRenamed(self):
    # Windows can't rename an open file.
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      source = root / 'Grammar.txt'
      target = root / 'explicit.pickle'
      source.write_text("start: 'original' NEWLINE ENDMARKER\n")
      temporary_files = []
      create = tempfile.NamedTemporaryFile

      def Create(*args, **kwargs):
        temporary_files.append(create(*args, **kwargs))
        return temporary_files[-1]

      def Replace(*args):
        self.assertTrue(temporary_files[-1].file.closed)
        replace(*args)

      replace = os.replace
      with mock.patch.object(tempfile, 'NamedTemporaryFile', Create):
        with mock.patch.object(os, 'replace', side_effect=Replace) as mocked:
          driver.load_grammar(str(source), gp=str(target))
      mocked.assert_called_once()
      self.assertEqual({source, target}, set(root.iterdir()))

  def testDamagedCacheIsReplaced(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      source = root / 'Grammar.txt'
      target = root / 'explicit.pickle'
      source.write_text("start: 'original' NEWLINE ENDMARKER\n")
      driver.load_grammar(str(source), gp=str(target))
      intact = target.read_bytes()
      for damaged in (b'', b'not a pickle', intact[:len(intact) // 2],
                      pickle.dumps(None), pickle.dumps({})):
        with self.subTest(damaged=damaged[:12]):
          target.write_bytes(damaged)
          grammar = driver.load_grammar(str(source), gp=str(target))
          self.assertIn('original', grammar.keywords)
          self.assertEqual(intact, target.read_bytes())

  def testImportFromZipArchive(self):
    root = Path(yapf.__file__).parent
    third_party = Path(yapf_third_party.__file__).parent
    with tempfile.TemporaryDirectory() as directory:
      archive = os.path.join(directory, 'yapf.zip')
      with zipfile.ZipFile(archive, 'w') as target:
        for package in (root, third_party):
          for path in package.rglob('*'):
            if path.suffix in ('.py', '.txt'):
              target.write(str(path), str(path.relative_to(package.parent)))
      environment = dict(
          os.environ,
          PYTHONPATH=os.pathsep.join([archive] + [p for p in sys.path if p]),
          PYTHONDONTWRITEBYTECODE='1')
      output = subprocess.check_output([
          sys.executable, '-c',
          'import yapf; from yapf.yapflib.yapf_api import FormatCode; '
          'print(yapf.__file__); print(FormatCode("x=1\\n")[0])'
      ],
                                       cwd=directory,
                                       env=environment,
                                       universal_newlines=True)
      self.assertIn('yapf.zip', output)
      self.assertIn('x = 1', output)


if __name__ == '__main__':
  unittest.main()
