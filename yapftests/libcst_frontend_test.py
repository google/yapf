# Copyright 2026 Google Inc. All Rights Reserved.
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
"""Contracts for the LibCST parser, emission bridge and public tree API."""

import ast
import builtins
import importlib.util
import sys
import threading
import unittest
from concurrent import futures
from unittest import mock

import libcst as cst

from yapf.layout import frontend
from yapf.layout import tokens
from yapf.layout import utils
from yapf.yapflib import errors
from yapf.yapflib import yapf_api

from yapftests import yapf_test_helper


class LibCSTFrontendTest(yapf_test_helper.YAPFTest):

  def assertStable(self, source, expected=None, **kwargs):
    kwargs.setdefault('style_config', 'pep8')
    result, _ = yapf_api.FormatCode(source, **kwargs)
    if expected is not None:
      self.assertCodeEqual(expected, result)
    try:
      before = ast.dump(ast.parse(source))
    except SyntaxError:
      pass  # Newer syntax than this interpreter's own.
    else:
      self.assertEqual(before, ast.dump(ast.parse(result)))
    self.assertEqual(result, yapf_api.FormatCode(result, **kwargs)[0])
    return result

  def testSourceRoundTrip(self):
    cases = [
        '',
        '\n',
        '# only a comment\n',
        'x=1\n',
        'x=1',
        'x=1\r\n # first\r\n # second\r\n',
        'x = (1  # inline\n     + 2)\n',
        'def f():\n\treturn "a\\nb"\n',
        'x = 1 + \\\n    2\n',
        'x = f"value={a!r:>{width}}"\n',
    ]
    for source in cases:
      with self.subTest(source=source):
        normalized = source if source.endswith('\n') else source + '\n'
        module = frontend.ParseModule(source)
        self.assertEqual(normalized, module.code)
        state = frontend._Emissions(module)
        module._codegen(state)
        self.assertEqual(normalized, ''.join(state.tokens))

  def testCallPunctuationMaterialized(self):
    tree = frontend.ParseCode('f(a, b=2)\n')
    leaves = [
        leaf for leaf in tree.leaves()
        if leaf.type not in (tokens.NEWLINE, tokens.ENDMARKER)
    ]
    self.assertEqual(['f', '(', 'a', ',', 'b', '=', '2', ')'],
                     [leaf.value for leaf in leaves])
    self.assertEqual([0, 1, 2, 3, 5, 6, 7, 8], [leaf.column for leaf in leaves])

  def testMultipleLexicalTokensPerOperator(self):
    tree = frontend.ParseCode('x is not y and x not in z\n')
    self.assertEqual(
        ['x', 'is', 'not', 'y', 'and', 'x', 'not', 'in', 'z'],
        [leaf.value for leaf in tree.leaves() if leaf.type == tokens.NAME])

  def testStringInteriorsAreOpaque(self):
    source = '''x=f"{a +  b=}:{x!r:>{width}}"\ny=("a" f"{b}")\n'''
    tree = frontend.ParseCode(source)
    strings = [
        leaf.value for leaf in tree.leaves() if leaf.type == tokens.STRING
    ]
    self.assertEqual(['f"{a +  b=}:{x!r:>{width}}"', '"a"', 'f"{b}"'], strings)
    self.assertStable(source)

  def testMultilineStringPositions(self):
    tree = frontend.ParseCode('x="""first\nsecond"""; y=2\n')
    second_name = next(leaf for leaf in tree.leaves() if leaf.value == 'y')
    self.assertEqual((2, 11), (second_name.lineno, second_name.column))

  def testNonAsciiSourcePositions(self):
    source = '\u2118=1; a\u0301=2\n'
    tree = frontend.ParseCode(source)
    second_name = next(
        leaf for leaf in tree.leaves() if leaf.value == 'a\u0301')
    self.assertEqual((1, 5), (second_name.lineno, second_name.column))
    self.assertStable(source)

  def testFooterRoundTripWorkaround(self):
    # Regression for LibCST (1.9.0 and 1.10.0) dropping indented EOF comments.
    for prefix in ('x=1\n', 'if x:\n pass\n', '# header\n'):
      for indent in (' ', '    ', '\t'):
        source = prefix + indent + '# first\n' + indent + '# second\n'
        with self.subTest(source=source):
          module = frontend.ParseModule(source)
          self.assertEqual(source, module.code)
          result = self.assertStable(source)
          self.assertEqual(1, result.count('# first'))
          self.assertEqual(1, result.count('# second'))

  def testFooterWorkaroundDoesNotLeaveSentinel(self):
    result = self.assertStable('x=1\n # one\n # two\n')
    self.assertNotIn('pass', result)

  def testLossyParserFailsClosed(self):
    lossy = cst.parse_module('x=2\n')
    with mock.patch.object(frontend.cst, 'parse_module', return_value=lossy):
      with self.assertRaises(SyntaxError):
        frontend.ParseModule('x=1\n')

  def testTreeApiDoesNotMutateModule(self):
    source = 'def f(a,b=2):\n return a+b\n'
    module = cst.parse_module(source)
    first = yapf_api.FormatTree(module)
    self.assertEqual(source, module.code)
    self.assertEqual(first, yapf_api.FormatTree(module))
    self.assertEqual(first, yapf_api.FormatCode(source)[0])

  def testConstructedModule(self):
    module = cst.Module(body=[
        cst.SimpleStatementLine(body=[
            cst.Assign(
                targets=[cst.AssignTarget(cst.Name('x'))],
                value=cst.Integer('1'))
        ])
    ])
    self.assertEqual('x = 1\n', yapf_api.FormatTree(module))

  def testConstructedModuleWithSharedNodes(self):
    name = cst.Name('a')
    expression = cst.BinaryOperation(name, cst.Add(), name)
    module = cst.Module(body=[
        cst.SimpleStatementLine(
            body=[cst.Assign([cst.AssignTarget(name)], expression)])
    ])
    before = module.code
    self.assertEqual('a = a + a\n', yapf_api.FormatTree(module))
    self.assertEqual(before, module.code)

  def testUnsupportedSyntaxKeepsFilename(self):
    with mock.patch.object(frontend._Lowering, 'Lower_TypeAlias', None):
      with self.assertRaisesRegex(errors.YapfError,
                                  r'example.py:1:1:.*TypeAlias'):
        yapf_api.FormatCode('type Alias = int\n', filename='example.py')

  def testLossyParserReportsLocatedError(self):
    lossy = cst.parse_module('x=2\n')
    with mock.patch.object(frontend.cst, 'parse_module', return_value=lossy):
      with self.assertRaisesRegex(errors.YapfError, r'example.py:1:1:'):
        yapf_api.FormatCode('x=1\n', filename='example.py')

  def testNonSyntaxExceptionsHaveUsefulMessages(self):
    self.assertEqual('internal error',
                     errors.FormatErrorMsg(ValueError('internal error')))

  def testTreeApiRejectsOtherTrees(self):
    with self.assertRaisesRegex(TypeError, 'libcst.Module'):
      yapf_api.FormatTree(ast.parse('x=1'))
    with self.assertRaisesRegex(TypeError, 'libcst.Module'):
      yapf_api.FormatTree(frontend.ParseCode('x=1'))

  def testRemovedAstApi(self):
    self.assertFalse(hasattr(yapf_api, 'FormatAST'))

  def testParserPackagesAreRemoved(self):
    self.assertIsNone(importlib.util.find_spec('yapf.pyparser'))
    self.assertIsNone(importlib.util.find_spec('yapf.pytree'))
    if importlib.util.find_spec('yapf_third_party') is not None:
      self.assertIsNone(importlib.util.find_spec('yapf_third_party._ylib2to3'))

  def testNoLegacyParserImported(self):
    original_import = builtins.__import__

    def _CheckedImport(name, *args, **kwargs):
      if '_ylib2to3' in name or name.startswith(('lib2to3', 'yapf.pyparser')):
        self.fail('Legacy parser import: ' + name)
      return original_import(name, *args, **kwargs)

    with mock.patch.object(builtins, '__import__', side_effect=_CheckedImport):
      self.assertStable('result=type(value)\n')

  def testSyntaxErrorHasFilenameAndLocation(self):
    with self.assertRaisesRegex(errors.YapfError, r'broken.py:\d+:\d+:'):
      yapf_api.FormatCode('if:\n pass\n', filename='broken.py')

  def testKnownUpstreamClassArgumentRestriction(self):
    # Valid Python, but LibCST (1.9.0 and 1.10.0) rejects this ordering.
    # Keep the limitation visible until the dependency can represent it.
    source = 'class C(metaclass=M,*bases): pass\n'
    ast.parse(source)
    with self.assertRaisesRegex(errors.YapfError,
                                'Positional argument follows keyword argument'):
      yapf_api.FormatCode(source, filename='class_order.py')

  def testModernPythonValidation(self):
    for source in ('x=100L\n', 'f(x for x in y,)\n',
                   'try:\n pass\nexcept:\n pass\nexcept:\n pass\n'):
      with self.subTest(source=source):
        with self.assertRaises(errors.YapfError):
          yapf_api.FormatCode(source)

  def testParenthesizedAnnotationTargetIsRejected(self):
    # Valid Python, but LibCST (1.9.0 and 1.10.0) rejects it.
    with self.assertRaisesRegex(errors.YapfError, r'a.py:\d+:\d+:'):
      yapf_api.FormatCode('(x): int = 1\n', filename='a.py')

  def testBackslashOnlyLines(self):
    # LibCST 1.9.0 drops these lines or reports an error, 1.10.0 rejects them.
    # They do nothing, so they become empty lines.
    self.assertStable('x\n\\\ny\n', 'x\n\ny\n')
    self.assertStable('x\n\\\n\\\ny\n', 'x\n\ny\n')
    self.assertStable('\\\nx\n', 'x\n')
    self.assertStable('\\\n\n\fx=1\n', 'x = 1\n')
    self.assertStable('if a:\n    b=1\n\f\\\n    c=2\nd=3\n',
                      'if a:\n    b = 1\n\n    c = 2\nd = 3\n')
    self.assertStable('\\\n\nx = [\n# yapf: disable\n2,\n]\n',
                      'x = [\n    # yapf: disable\n    2,\n]\n')

  def testIndentationInFrontOfBackslash(self):
    # The first indentation counts, not that of the statement. CPython 3.9 does
    # not agree in all cases, so there is no comparison with its AST.
    cases = (
        ('if x:\n  \\\na\nb\n', 'if x:\n\n    a\nb\n'),
        ('if x:\n  a\n  \\\nb\nc\n', 'if x:\n    a\n\n    b\nc\n'),
        ('if x:\n    \\\n\\\n    a\n', 'if x:\n\n    a\n'),
        ('if x:\n\\\n  \\\n      a\n  b\n', 'if x:\n\n    a\n    b\n'),
        ('if x:\n    b\n\\\n# c\n\\\nd\n', 'if x:\n    b\n\n# c\n\nd\n'),
    )
    for source, expected in cases:
      with self.subTest(source=source):
        self.assertEqual(expected, yapf_api.FormatCode(source)[0])

  def testBackslashOnlyLineAfterDedent(self):
    source = 'if x:\n    if y:\n        a\n    \\\n    b=1\n\\\nelse:\n    c\n'
    expected = 'if x:\n    if y:\n        a\n\n    b{}1\n\nelse:\n    c\n'
    self.assertStable(source, expected.format(' = '))
    self.assertStable(source, expected.format('='), lines=[(1, 1)])
    self.assertStable('# yapf: disable\n' + source,
                      '# yapf: disable\n' + expected.format('='))

  def testBackslashInFrontOfEmptyLine(self):
    self.assertStable('@d \\\n\ndef f(): pass\n', '@d\ndef f():\n    pass\n')
    self.assertStable('x=1 \\\n\ny=1\n', 'x = 1\n\ny = 1\n')

  def testContinuationsInDefinitions(self):
    for source in ('def f{}(a:int,b=1){}->{}int: pass\n',
                   'def f{}[T]{}(a:T)->{}T: pass\n',
                   'async def f{}({}a:int,{}b=1): pass\n',
                   'class C{}[T]{}(A,{}b=c): pass\n'):
      for gap in range(4):
        gaps = [' \\\n  ' if gap in (i, 3) else '' for i in range(3)]
        for style in ('pep8', 'google', 'yapf', 'facebook'):
          with self.subTest(source=source, gap=gap, style=style):
            self.assertStable(source.format(*gaps), style_config=style)

  def testContinuationInDictionaryValue(self):
    source = 'x = {a: \\\n b, **c}\n'
    for style in ('pep8', 'google', 'yapf', 'facebook'):
      with self.subTest(style=style):
        result = yapf_api.FormatCode(source, style_config=style)[0]
        self.assertEqual(
            ast.dump(ast.parse(source)), ast.dump(ast.parse(result)))

  def testWhitespaceAfterConversionInFString(self):
    source = 'x = f"{a!r :>5}{b!s  }"\n'
    self.assertEqual(source, yapf_api.FormatCode(source)[0])

  def testLineBreakAfterConversionInFString(self):
    source = 'y = f"""{\n    a!r\n}"""\nz = f"""\n{f(\n a)!r\n  } b"""\n'
    self.assertEqual(source, yapf_api.FormatCode(source)[0])

  def testBackslashOnlyLinesAndComments(self):
    self.assertStable('x\n# c\n\\\ny\n', 'x\n# c\n\ny\n')
    self.assertStable('x\n\\\n# c\ny\n', 'x\n\n# c\ny\n')
    self.assertStable('f(a,  # c\n  \\\n  b)\n')
    self.assertStable('def f():\n    x=1\n    \\\n    # c\n    y=2\n',
                      'def f():\n    x = 1\n\n    # c\n    y = 2\n')
    self.assertStable('if a:\n    # c\n\n    \\\n    b\n',
                      'if a:\n    # c\n\n    b\n')

  def testBackslashThatContinuesNothingIsRejected(self):
    for source in ('x\n\\\n', 'x\n\\', 'x \\'):
      with self.subTest(source=source):
        with self.assertRaises(errors.YapfError):
          yapf_api.FormatCode(source)

  def testBackslashOnlyLineInStringIsNotChanged(self):
    source = 'x = """\n\\\n"""\n'
    self.assertStable(source, source)
    try:
      result = yapf_api.FormatCode(source + '\\\ny\n')[0]
    except errors.YapfError:
      return
    self.assertEqual(source + '\ny\n', result)

  def testEveryStatementAndExpressionHasALayoutRule(self):
    leaves = {
        'BaseSuite', 'Break', 'Continue', 'Ellipsis', 'Float',
        'FormattedString', 'Imaginary', 'Integer', 'MatchSingleton',
        'MatchValue', 'Name', 'Pass', 'SimpleString', 'TemplatedString', 'Tuple'
    }
    bases = (cst.BaseStatement, cst.BaseSmallStatement, cst.BaseSuite,
             cst.BaseExpression, cst.MatchPattern)
    for name in dir(cst):
      node = getattr(cst, name)
      if (not name.startswith('Base') and isinstance(node, type) and
          issubclass(node, bases) and node not in bases and
          name not in leaves and name != 'MatchSequence'):
        with self.subTest(node=name):
          self.assertTrue(hasattr(frontend._Lowering, 'Lower_' + name))

  def testTypeParameterStarsStayAttached(self):
    for header in ('def f{}(x): pass\n', 'class C{}(B): pass\n',
                   'type X{}=1\n'):
      source = header.format(
          '[\n T,* Ts,** P, # a long comment that forces it\n]')
      for style in ('pep8', 'google', 'yapf', 'facebook'):
        with self.subTest(source=source, style=style):
          result = self.assertStable(
              source,
              style_config='{based_on_style: %s, column_limit: 30}' % style)
          self.assertIn('*Ts', result)
          self.assertIn('**P', result)

  def testLongGenericDefinitions(self):
    for style in ('pep8', 'google', 'yapf', 'facebook'):
      for header in (
          'def function_name{}(argument_one: TypeVariableOne, '
          'argument_two: TypeVariableTwo = None) -> Result:\n',
          'class ClassName{}(Base[TypeVariableOne], metaclass=M):\n'):
        source = (
            header.format('[TypeVariableOne: SomeVeryLongBound, '
                          'TypeVariableTwo: AnotherLongBound]') + '  pass\n')
        with self.subTest(style=style, source=source):
          result = self.assertStable(source, style_config=style)
          self.assertLessEqual(max(map(len, result.splitlines())), 80)

  def testCommentBeforeMultilineString(self):
    for string in ('"""a\n    """', "f'''{a}\n    '''"):
      for blank in ('', '\n'):
        source = ('def f():\n' + blank + '    # type: () -> int\n    ' +
                  string + '\n    # comment\n    return 1\n')
        with self.subTest(source=source):
          self.assertStable(source, source)

  def testCommentBetweenDocstringAndDedent(self):
    source = ('class A:\n\n    def f():\n        pass\n\n    # comment\n'
              '    """a\n    b"""\n')
    self.assertStable(source, source)

  def testDisabledCommentBeforeMultilineString(self):
    source = 'def f():\n    # yapf: disable\n    """a\n    b"""\n    x  =  1\n'
    self.assertStable(source, source)
    source = ('def f():\n    b\n\n\n# yapf: disable\n"""a\nb"""\nx  =  1\n')
    self.assertStable(source, source)
    source = 'def f():\n    # c\n    """a\n    b"""\n    x  =  1\n    y  =  2\n'
    self.assertStable(
        source, source.replace('y  =  2', 'y = 2'), lines=[(6, 6)])

  def testCommentsAfterNestedDedent(self):
    source = ('def f():\n    if a:\n        b\n        # one\n\n    # two\n'
              '    # three\n\n\n# four\nx\n')
    self.assertStable(source, source)
    tree = frontend.ParseCode('if a:\n  if b:\n    c\n    # d\n  # e\n# f\nx\n')
    dedents = [leaf for leaf in tree.leaves() if leaf.type == tokens.DEDENT]
    self.assertEqual([('    # d\n  # e\n# f\n', 7), ('', 7)],
                     [(leaf.prefix, leaf.lineno) for leaf in dedents])

  def testParenthesizedLiteralPatterns(self):
    for pattern in ('(1)', '((1))', '(None)', '(-1)', '("a")', '(a.b)',
                    '(1) as y', '[(1), 2]', '{"a": (1)}', 'C(a=(1))',
                    '(True) | (False)', 'C(1 as x, y)', 'x as y, z'):
      with self.subTest(pattern=pattern):
        source = 'match x:\n    case ' + pattern + ':\n        pass\n'
        self.assertStable(source, source)

  def testVariadicAnnotationWrapping(self):
    # Not obviously good, but what YAPF has always done.
    self.assertStable(
        'def negative_lookahead(self, func: Callable[..., object], '
        '*args: object) -> bool: pass\n',
        'def negative_lookahead(self, func: Callable[..., object], *args:\n'
        '                       object) -> bool:\n    pass\n')

  def testWalrusContexts(self):
    tree = frontend.ParseCode('f(a:=1)\nf(b:=1,2)\nx[c:=1]\n{d:=1}\n[e:=1]\n')
    self.assertEqual(
        ['argument', 'argument', 'subscript', 'dictsetmaker', 'namedexpr_test'],
        [
            utils.NodeName(leaf.parent)
            for leaf in tree.leaves()
            if leaf.value == ':='
        ])

  def testLossyParserPointsAtTheLine(self):
    lossy = cst.parse_module('x=1\ny=2\n')
    with mock.patch.object(frontend.cst, 'parse_module', return_value=lossy):
      with self.assertRaisesRegex(errors.YapfError, r'a.py:2:1:'):
        yapf_api.FormatCode('x=1\ny=3\n', filename='a.py')

  def testAsyncOnItsOwnLineIsRejected(self):
    # Valid Python, but LibCST (1.9.0 and 1.10.0) can't represent it.
    with self.assertRaisesRegex(errors.YapfError, 'a.py:1:1:.*LibCST'):
      yapf_api.FormatCode('[x async\n for x in y]\n', filename='a.py')

  def testBackslashAtEndOfFile(self):
    self.assertStable('x=1\n \\\n  \n', 'x = 1\n')
    self.assertStable('x=1 \\\n\n', 'x = 1\n')
    self.assertStable('x = 1 \\\n\ny=1\n', 'x = 1\n\ny = 1\n')
    self.assertStable('x = 1 \\\n  # c\n', 'x = 1 \\\n  # c\n')
    self.assertStable('x=1\n# \\\n \\\n  \n', 'x = 1\n# \\\n')

  def testLoneSurrogate(self):
    with self.assertRaisesRegex(errors.YapfError, r'a.py:2:4:.*Unicode'):
      yapf_api.FormatCode('x=1\ny="\ud800"\n', filename='a.py')

  def testFormFeeds(self):
    # LibCST loses a form feed in front of a statement, but not in a string.
    self.assertStable('\fx=1\n', 'x = 1\n')
    self.assertStable(' \fx=1\n', 'x = 1\n')
    self.assertStable('x=1\n\fy="\f"\n', 'x = 1\ny = "\f"\n')
    self.assertStable('x=1\n\f\ny=2\n', 'x = 1\n\ny = 2\n')
    self.assertStable('if x:\n\f    y=1\n    z\n', 'if x:\n    y = 1\n    z\n')
    self.assertStable(
        'class A:\n\n\f  def f(): pass\n  def g(): pass\n',
        'class A:\n\n    def f():\n        pass\n\n'
        '    def g():\n        pass\n')

  def testWhitespaceThatLibCSTLoses(self):
    self.assertStable('try:\n a\nexcept A :\n b\n',
                      'try:\n    a\nexcept A:\n    b\n')
    self.assertStable('try:\n a\nexcept (A,B)  : # c\n b\n',
                      'try:\n    a\nexcept (A, B):  # c\n    b\n')
    self.assertStable('\f"""a\nb"""\nx=1\n', '"""a\nb"""\nx = 1\n')
    source = 'try:\n    a\nexcept A \\\n  :\n    b\n'
    self.assertStable(source, source)
    source = '# yapf: disable\ntry:\n    a\nexcept A  :\n    b  =1\n'
    self.assertStable(source, source)
    # Positions are those of the source, not of the generated code.
    tree = frontend.ParseCode('try: a\nexcept A \\\n  : b\nx\n')
    self.assertEqual([(3, 4), (4, 0)], [(leaf.lineno, leaf.column)
                                        for leaf in tree.leaves()
                                        if leaf.value in ('b', 'x')])

  def testOnlyLostWhitespaceIsRestored(self):
    module = cst.parse_module('x = "a"\n')
    for source, line in (('x = "a"\n', None), ('\fx = \\\n "a"\n \f', None),
                         ('x = " a"\n', 1), ('x = "a"\ny\n', 2), ('x = "a"', 1),
                         ('\n\nx = "a"\n', 1), ('y = "a"\n', 1)):
      with self.subTest(source=source):
        state = frontend._Emit(module, source)
        self.assertEqual(line, state.lost_line)
        if line is None:
          self.assertEqual(source, ''.join(state.tokens))

  def testLongChains(self):
    # LibCST nests these; the previous parser did not.
    limit = sys.getrecursionlimit()
    stack_size = threading.stack_size()
    count = 600
    for source in ('x = ' + ' + '.join('a' * count),
                   'x = ' + 'a' + '.b' * count, 'x = (' + '"a"\n' * count + ')',
                   'if a:\n  b\n' + 'elif c:\n  d\n' * count):
      with self.subTest(source=source[:20]):
        tree = frontend.ParseCode(source)
        self.assertEqual(source.count('a'), str(tree).count('a'))
        tree = frontend.LowerModule(frontend.ParseModule(source))
        self.assertEqual(source.count('a'), str(tree).count('a'))
    self.assertEqual(limit, sys.getrecursionlimit())
    self.assertEqual(stack_size, threading.stack_size())
    yapf_api.FormatCode('if a:\n  b\n' + 'elif c:\n  d\n' * count)

  def testVeryLongChainsDontCrash(self):
    # This overflows the native parser on a stack of the usual size. Python 3.12
    # and 3.13 can't process as many nested nodes, but have to say so.
    try:
      frontend.ParseCode('if a:\n  b\n' + 'elif c:\n  d\n' * 9000)
    except RecursionError:
      self.assertIn(sys.version_info[:2], ((3, 12), (3, 13)))

  def testDeepStackIsThreadSafe(self):
    limit = sys.getrecursionlimit()
    sources = ['x = ' + ' + '.join('a' * n) for n in (600, 900, 1500, 700)] * 2
    with futures.ThreadPoolExecutor(4) as executor:
      trees = list(executor.map(frontend.ParseCode, sources))
    self.assertEqual([source + '\n' for source in sources],
                     [str(tree) for tree in trees])
    self.assertEqual(limit, sys.getrecursionlimit())

  def testRecursionLimitIsOnlyRaisedWhenNeeded(self):
    with mock.patch.object(sys, 'setrecursionlimit') as setter:
      self.assertStable('x=1\n', 'x = 1\n')
    setter.assert_not_called()

  def testAdjacentTemplateStringsAreRejected(self):
    # Valid in Python 3.14, but LibCST (1.9.0 and 1.10.0) can't represent them.
    with self.assertRaisesRegex(errors.YapfError, 'a.py:1:1:.*LibCST'):
      yapf_api.FormatCode('x = t"a" t"b"\n', filename='a.py')

  def testDeepStackPropagatesErrors(self):
    limit = sys.getrecursionlimit()
    source = 'x = ' + ' + '.join('a' * 600) + '\nif:\n'
    with self.assertRaisesRegex(errors.YapfError, r'deep.py:\d+:\d+:'):
      yapf_api.FormatCode(source, filename='deep.py')
    self.assertEqual(limit, sys.getrecursionlimit())

  def testStackSizeIsValidOnWindows(self):
    # threading.stack_size() rejects it otherwise, and long chains crash.
    self.assertLess(frontend._STACK_SIZE, 256 * 1024 * 1024)

  def testWorksWithoutThreads(self):
    limit = sys.getrecursionlimit()
    with mock.patch.object(
        threading.Thread, 'start', side_effect=RuntimeError('no threads')):
      self.assertStable('x=1\n', 'x = 1\n')
    self.assertEqual(limit, sys.getrecursionlimit())

  def testSelectedLines(self):
    source = 'a= 1\nb= 2\nc= 3\n'
    self.assertStable(source, 'a= 1\nb = 2\nc= 3\n', lines=[(2, 2)])

  def testDisabledCommentsAtEndOfFile(self):
    source = '# yapf: disable\ndef f():\n    x= 1\n# yapf: enable\n'
    self.assertStable(source, source)

  def testMatchSequencePatterns(self):
    patterns = [
        '[x,*rest]', '*head,tail', '(x,*rest)', '[*_]', '(1 | 2) as x',
        '{"x":Point(a,b),**rest}'
    ]
    for pattern in patterns:
      with self.subTest(pattern=pattern):
        self.assertStable('match subject:\n case ' + pattern +
                          ':\n  result=1\n')

  def testAsyncDecoratedFunctionAndComprehensions(self):
    source = ('@decorate(x)\nasync def f(items):\n'
              ' async for a,b in items:\n'
              '  async with a as x,b as y:\n'
              '   result=[await f(x) async for x in y if x]\n')
    self.assertStable(source)

  def testParenthesizedWithAndExceptStar(self):
    source = ('try:\n with (a as b,c as d,):\n  f(b,d)\n'
              'except* (ValueError,TypeError) as e:\n g(e)\n')
    self.assertStable(source)

  def testExplicitContinuations(self):
    source = 'result = first + \\\n second\n'
    self.assertStable(source)

  def testLayoutLeafIdentityAndOrdering(self):
    source = ('@d\ndef f(x:int=1,/,*args,**kwargs):\n'
              ' return {k:v for k,v in values if k}\n')
    tree = frontend.ParseCode(source)
    leaves = list(tree.leaves())
    self.assertEqual(len(leaves), len({id(leaf) for leaf in leaves}))
    self.assertEqual(list(range(len(leaves))), [leaf._start for leaf in leaves])
    self.assertTrue(all(leaf.parent is not None for leaf in leaves))


if __name__ == '__main__':
  unittest.main()
