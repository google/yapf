# Copyright 2026 The YAPF Authors. All Rights Reserved.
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
"""Tests for the combination of the PEP features."""

import ast
import sys
import unittest

from yapf.yapflib.yapf_api import FormatCode


class PepIntegrationTest(unittest.TestCase):

  def assertFormatting(self, source, expected=None, style='pep8'):
    result, _ = FormatCode(source, style_config=style)
    if expected is not None:
      self.assertEqual(expected, result)
    again, changed = FormatCode(result, style_config=style)
    self.assertEqual(result, again)
    self.assertFalse(changed)
    if sys.version_info >= (3, 15):
      self.assertEqual(ast.dump(ast.parse(source)), ast.dump(ast.parse(result)))
    return result

  def testFeaturesComposeInTheSameModule(self):
    sources = [
        'lazy from collections.abc import Iterable\n'
        'def flatten[T=int](groups:Iterable[list[T]])->tuple[T,...]:\n'
        ' return tuple(*items for items in groups)\n',
        'type Message[T=int]=tuple[T,str]\nlazy import json\n'
        'result=t"{data["name"]}"\n',
        'try:\n result=tuple(*items for items in groups)\n'
        'except* ValueError,TypeError,RuntimeError:\n'
        ' error=t"{info["reason"]}"\n',
        'lazy from types import SimpleNamespace\n'
        'class Collection[T=int](Base[T]):\n'
        ' type Member[U=str]=tuple[T,U]\n'
        ' def render(self):\n  return t"{self.values["first"]}"\n',
        'type Alias[T=type(t"payload")]=list[T]\n',
        'result=t"{[*items for items in groups]}"\n',
    ]
    for source in sources:
      for name in ('pep8', 'google', 'yapf', 'facebook'):
        for limit in (32, 79):
          with self.subTest(source=source, style=name, limit=limit):
            self.assertFormatting(
                source,
                style={
                    'BASED_ON_STYLE': name,
                    'COLUMN_LIMIT': limit,
                    'DEDENT_CLOSING_BRACKETS': True
                })

  def testSoftKeywordsDoNotInterfere(self):
    sources = [
        'def lazy[type=int](lazy:type)->type:\n return lazy\n',
        'type lazy[type=int]=list[type]\n',
        'lazy from lazy import type as lazy\n',
        'type type[lazy=int]=list[lazy]\n',
        'lazy(lambda type:type,lazy=type)\n',
    ]
    for source in sources:
      with self.subTest(source=source):
        self.assertFormatting(source)

  def testBackslashContinuationsInDefinitions(self):
    styles = [{
        'BASED_ON_STYLE': name,
        'COLUMN_LIMIT': limit
    } for name in ('pep8', 'google', 'yapf', 'facebook') for limit in (24, 79)]
    # Each '@' is a place for a continuation.
    templates = (
        'def f@()@: pass\n',
        'def f@(a, b=1)@: pass\n',
        'def f@(a: int, *b: str)@->@int: pass\n',
        'def f@(a: int = 3,)@->@int: pass\n',
        'def f@[T]@(a)@: pass\n',
        'def f@[T: int, *U]@(a: T, b=1)@->@T: pass\n',
        'async def f@(a: int)@->@int: pass\n',
        'async def f@[T]@(a: T)@->@T: pass\n',
        'class A:\n  def f@(self, a: int)@->@int: pass\n',
        'class A:\n  async def f@[T]@(self, a: T)@->@T: pass\n',
        'class A@(B, m=1)@: pass\n',
        'class A@[T: int]@(B[T])@: pass\n',
    )
    for template in templates:
      parts = template.split('@')
      gaps = len(parts) - 1
      for continuation in (' \\\n    ', ' \\\n\\\n  \\\n '):
        for selected in [{i} for i in range(gaps)] + [set(range(gaps))]:
          source = parts[0]
          for i, part in enumerate(parts[1:]):
            source += (continuation if i in selected else ' ') + part
          # New syntax can only be compared on interpreters that support it.
          native = sys.version_info >= (3, 12) or '[T' not in template
          for style in styles:
            with self.subTest(source=source, style=style):
              result = self.assertFormatting(source, style=style)
              if native:
                self.assertEqual(
                    ast.dump(ast.parse(source)), ast.dump(ast.parse(result)))

  def testCommentBeforeContinuationLine(self):
    # These used to hang.
    for source in ('x = [\n    a,  # c\n    \\\n    b]\n', '# c\n\\\nx = 1\n',
                   'def f(\n    a,  # c\n    \\\n    b) -> int:\n    pass\n',
                   'x = [\n    a,  # c\n    \\\n    # d\n    b]\n'):
      with self.subTest(source=source):
        result = self.assertFormatting(source)
        self.assertEqual(source.count('#'), result.count('#'))
        self.assertEqual(
            ast.dump(ast.parse(source)), ast.dump(ast.parse(result)))

  def testParametersAfterContinuation(self):
    self.assertFormatting('def f \\\n  (a:int=3)->int:\n  pass\n',
                          'def f \\\n  (a:int=3)->int:\n    pass\n')
    self.assertFormatting('def f[T] \\\n  (a:T)->T: pass\n',
                          'def f[T] \\\n  (a:T)->T:\n    pass\n')

  def testBracesAfterNestedFormatSpecField(self):
    # In a format spec, CPython reads '{{' as text only after a nested field.
    for literal in ('f"{x:{y}{{}"', 't"{x:{y}{{}"', "f'{x:{y}a{{b}'",
                    'f"{x:{{1: 2}[1]}}"'):
      with self.subTest(literal=literal):
        self.assertFormatting('x=%s\n' % literal, 'x = %s\n' % literal)

  def testMatchKeywordsAsSubjectAndPattern(self):
    for subject in ('match', 'case', 'type', 'lazy'):
      with self.subTest(subject=subject):
        self.assertFormatting(
            'match %s:\n case %s: pass\n' % (subject, subject),
            'match %s:\n    case %s:\n        pass\n' % (subject, subject))

  def testRangeFormattingAcrossNewSyntax(self):
    source = ('type Alias[T=int]=list[T]\nresult=t"{value # field\n}"\n'
              'lazy  import json\n')
    expected = ('type Alias[T=int]=list[T]\nresult = t"{value # field\n}"\n'
                'lazy  import json\n')
    self.assertEqual((expected, True), FormatCode(source, lines=[(3, 3)]))
    self.assertEqual((expected, False), FormatCode(expected, lines=[(3, 3)]))

  def testDisabledRegionKeepsNewSyntaxVerbatim(self):
    prefix = ('# yapf: disable\ntype Alias[T=int]=list[T]\n'
              'result=t"{data["key"]}"\n# yapf: enable\n')
    source = prefix + 'lazy  import json\n'
    expected = prefix + 'lazy import json\n'
    self.assertFormatting(source, expected)

  def testDiffOutputAndFileName(self):
    source = 'type Alias[T=int]=list[T]\nvalue=t"{data["key"]}"\n'
    diff, changed = FormatCode(
        source, filename='new_syntax.py', print_diff=True)
    self.assertTrue(changed)
    self.assertIn('new_syntax.py', diff)
    self.assertIn('+type Alias[T = int] = list[T]', diff)
    self.assertIn('+value = t"{data["key"]}"', diff)


if __name__ == '__main__':
  unittest.main()
