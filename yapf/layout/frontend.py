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
"""LibCST front end for YAPF's token-oriented layout engine.

LibCST alone recognizes Python syntax. Its code generator supplies punctuation
and exact source spelling; the lowering below attaches formatting contexts to
those emissions. It does not tokenize source or maintain a Python grammar.

The code-generation hook is the one intentionally private LibCST dependency.
Keep it isolated here and test lossless reconstruction when updating LibCST.
"""

import functools
import re
import sys
import threading
from contextlib import contextmanager
from contextlib import nullcontext

import libcst as cst
from libcst._nodes.internal import CodegenState

from yapf.layout import tokens as token
from yapf.layout.roles import Kind
from yapf.layout.tree import Leaf
from yapf.layout.tree import Node


class UnsupportedSyntaxError(SyntaxError):
  """A valid LibCST construct without a YAPF layout rule."""


_OPERATORS = tuple(sorted(token.EXACT_TOKEN_TYPES, key=len, reverse=True))
# LibCST (1.9.0 and 1.10.0) loses whitespace in front of the colon of 'except'
# clauses without 'as' and after the conversion in f"{x!r }". It also loses form
# feeds in front of statements, and some backslashes.
_ANY_WHITESPACE = re.compile(r'\s')
_LOSABLE_WHITESPACE = re.compile(r'[ \t\f]')
_LOSABLE_WHITESPACE_OR_BACKSLASH = re.compile(r'[ \t\f]|\\\r?\n')
_BACKSLASH_LINES = re.compile(r'^(?:[ \t\f]*\\\r?\n)+[ \t\f]*(?=[^ \t\f])',
                              re.MULTILINE)
_INDENT_BEFORE_FORM_FEED = re.compile(r'^[ \t\f]*\f', re.MULTILINE)
_TRIVIA_NODES = frozenset({cst.Comment, cst.EmptyLine, cst.SimpleWhitespace})
_NUMBER_NODES = frozenset({cst.Integer, cst.Float, cst.Imaginary})
_STRING_NODES = frozenset(
    {cst.SimpleString, cst.FormattedString, cst.TemplatedString})
_BETWEEN_STATEMENTS = frozenset({token.NEWLINE, token.INDENT, token.DEDENT})
_REPLACEMENT_FIELDS = frozenset(
    {cst.FormattedStringExpression, cst.TemplatedStringExpression})
_NO_CONTEXT = nullcontext()
_WORD_OR_SPACE = re.compile(r'\s+|\w+')
_NAME_TYPES = {'async': token.ASYNC, 'await': token.AWAIT}


def _BlankBackslashLines(text):
  """Empty the lines that hold nothing but a backslash."""
  if '\\' not in text:
    return text
  return '\n'.join(
      '' if line.strip() == '\\' else line for line in text.split('\n'))


@functools.lru_cache(maxsize=1024)
def _SplitFragment(value):
  """Split a fixed syntax fragment emitted by LibCST, e.g. " = " or "*, ".

  These are never arbitrary source, literals, or identifiers. Only the finite
  vocabulary of punctuation and keywords in emissions is known here.

  Returns:
    A tuple of (token type, text) tuples; the type is None for whitespace.
  """
  result = []
  offset = 0
  while offset < len(value):
    word = _WORD_OR_SPACE.match(value, offset)
    if word:
      text = word.group()
      kind = None if text.isspace() else _NAME_TYPES.get(text, token.NAME)
      result.append((kind, text))
    else:
      text = next((op for op in _OPERATORS if value.startswith(op, offset)),
                  None)
      if text is None:
        raise RuntimeError('Unexpected LibCST code-generation fragment: %r' %
                           value)
      if text == '...':
        # The layout engine treats ellipsis as three connected dot tokens.
        result.extend([(token.DOT, '.')] * 3)
      else:
        result.append((token.EXACT_TOKEN_TYPES[text], text))
    offset += len(text)
  return tuple(result)


class _Emissions(CodegenState):
  """Observe LibCST serialization without lexing its original input.

  If the original source is given, whitespace that LibCST lost is put back, and
  lost_line tells where the source and the generated code differ otherwise.
  """

  def __init__(self, module, source=None, losable=None):
    super().__init__(module.default_indent, module.default_newline)
    self.leaves = []
    self.spans = {}
    self.stack = []
    self.starts = {}
    self.line = 1
    self.column = 0
    self.pending = ''
    self.opaque = 0
    self.pending_indent = None
    self.pending_dedents = []
    self.shared_nodes = False
    self.source = source
    self.losable = losable
    self.offset = 0
    self.lost_line = None

  def _RestoreWhitespace(self, value):
    """Emit the source's whitespace up to value if LibCST left it out."""
    source, end = self.source, self.offset
    # Line breaks can also get lost in the replacement field of an f-string.
    losable = _ANY_WHITESPACE if self.opaque else self.losable
    while not source.startswith(value, end):
      match = losable.match(source, end)
      if match is None:
        self.lost_line = self.line
        self.source = None
        return
      end = match.end()
    self._SkipTo(end)
    self.offset = end + len(value)

  def _SkipTo(self, end):
    lost = self.source[self.offset:end]
    if lost:
      self.tokens.append(lost)
      if not self.opaque:
        self.pending += lost
      self._AdvancePosition(lost)
      self.offset = end

  def Finish(self):
    """Check that nothing but whitespace is left of the source."""
    if self.source is None:
      return
    end = self.offset
    while end < len(self.source):
      match = self.losable.match(self.source, end)
      if match is None:
        self.lost_line = self.line
        return
      end = match.end()
    self._SkipTo(end)

  def before_codegen(self, node):
    if id(node) in self.starts:
      self.shared_nodes = True
    self.stack.append(node)
    self.starts[id(node)] = len(self.leaves)

  def after_codegen(self, node):
    self.spans[id(node)] = (self.starts[id(node)], len(self.leaves))
    self.stack.pop()

  def _AdvancePosition(self, text):
    if '\n' in text:
      self.line += text.count('\n')
      self.column = len(text.rsplit('\n', 1)[-1])
    else:
      self.column += len(text)

  def _AddLeaf(self, kind, text, position=None):
    # A string leaf is created after its (possibly multi-line) text has been
    # emitted, so its start is passed in instead of being the current position.
    position = position or (self.line, self.column)
    if '\\' in self.pending:
      if kind == token.NEWLINE:
        # The statement continues on an empty line, which formatting may remove.
        if '#' not in self.pending:
          self.pending = ''
      elif kind != token.DEDENT and (not self.leaves or self.leaves[-1].type
                                     in _BETWEEN_STATEMENTS):
        # A backslash in front of a statement does nothing. Keeping it in place
        # would be fragile: its indentation counts instead of the statement's.
        self.pending = _BlankBackslashLines(self.pending)
    if self.pending_indent is not None:
      # Whole lines in front of the first statement belong to the indent.
      indent, self.pending_indent = self.pending_indent, None
      end = self.pending.rfind('\n') + 1
      indent.prefix, self.pending = self.pending[:end], self.pending[end:]
      indent.lineno, indent.column = position[0], 0
    elif self.pending_dedents and kind != token.DEDENT:
      # Dedents precede the next token. The first one holds all comments in
      # between, whatever their indentation; AttachComments distributes them.
      for dedent in self.pending_dedents:
        dedent.lineno, dedent.column = position
      if '#' in self.pending:
        self.pending_dedents[0].prefix, self.pending = self.pending, ''
      self.pending_dedents = []
    if kind == token.DEDENT:
      leaf = Leaf(kind, text, ('', position))
      self.pending_dedents.append(leaf)
    else:
      leaf = Leaf(kind, text, (self.pending, position))
      self.pending = ''
    leaf._start = len(self.leaves)
    leaf._end = leaf._start + 1
    self.leaves.append(leaf)
    return leaf

  def add_token(self, value):
    if self.source is not None:
      if self.source.startswith(value, self.offset):
        self.offset += len(value)
      elif self.opaque and type(self.stack[-1]) not in _REPLACEMENT_FIELDS:
        self.lost_line, self.source = self.line, None
      else:
        self._RestoreWhitespace(value)
    self.tokens.append(value)
    if self.opaque:
      self._AdvancePosition(value)
      return
    # LibCST's node classes are final, and isinstance is slow for them.
    owner = type(self.stack[-1]) if self.stack else None
    if owner in _TRIVIA_NODES:
      self.pending += value
    elif owner is cst.Name:
      self._AddLeaf(_NAME_TYPES.get(value, token.NAME), value)
    elif owner is cst.Newline:
      # Only a statement/block header's trailing newline ends a logical line.
      if (len(self.stack) >= 3 and
          type(self.stack[-2]) is cst.TrailingWhitespace and
          type(self.stack[-3]) is not cst.ParenthesizedWhitespace):
        self._AddLeaf(token.NEWLINE, value)
      else:
        self.pending += value
    elif not value.strip():
      self.pending += value
    elif owner in _NUMBER_NODES:
      self._AddLeaf(token.NUMBER, value)
    else:
      for kind, text in _SplitFragment(value):
        if kind is None:
          self.pending += text
        else:
          self._AddLeaf(kind, text)
        self._AdvancePosition(text)
      return
    self._AdvancePosition(value)

  def add_indent_tokens(self):
    for indent in self.indent_tokens:
      self.add_token(indent)

  def increase_indent(self, value):
    super().increase_indent(value)
    self.pending_indent = self._AddLeaf(token.INDENT,
                                        ''.join(self.indent_tokens),
                                        (self.line, 0))

  def decrease_indent(self):
    super().decrease_indent()
    self._AddLeaf(token.DEDENT, '', (self.line, self.column))

  def record_syntactic_position(self, node, **kwargs):
    if type(node) in _STRING_NODES and not self.opaque:
      return self._StringContext()
    return _NO_CONTEXT

  @contextmanager
  def _StringContext(self):
    """Combine the tokens emitted in this context to a single string leaf."""
    if self.source is not None:
      end = self.offset
      match = self.losable.match(self.source, end)
      while match:
        end = match.end()
        match = self.losable.match(self.source, end)
      self._SkipTo(end)
    start = len(self.tokens)
    position = (self.line, self.column)
    self.opaque += 1
    try:
      yield
    finally:
      self.opaque -= 1
    self._AddLeaf(token.STRING, ''.join(self.tokens[start:]), position)


# LibCST nests 'elif' clauses, operator chains, method chains and implicitly
# concatenated strings. Its native parser and its code generator are recursive,
# although such source is flat for the layout engine. A few hundred links, as
# found in generated code, exceed Python's default recursion limit, and a few
# thousand overflow the usual stack, which ends the process.
# Python 3.12 and 3.13 have a fixed limit of their own, which allows for about
# 5000 nested nodes, or 1500 on Windows.
_RECURSION_LIMIT = 50000
# Only reserved; memory is used on demand. Windows needs less than 256 MB.
_STACK_SIZE = 240 * 1024 * 1024


class _DeepStack:
  """Runs functions in a thread with a large stack.

  If a function exceeds the recursion limit, it runs again with a higher one.
  The limit is global to the interpreter, so it is only raised when needed.
  """

  def __init__(self):
    self._lock = threading.Lock()
    self._active = 0
    self._recursion_limit = None

  def _RaiseLimit(self):
    with self._lock:
      if self._recursion_limit is None:
        self._recursion_limit = sys.getrecursionlimit()
        sys.setrecursionlimit(max(self._recursion_limit, _RECURSION_LIMIT))

  def _Leave(self):
    # Lowering the limit while another thread is deeper than that would be fatal
    # in Python 3.9.
    self._active -= 1
    if not self._active and self._recursion_limit is not None:
      sys.setrecursionlimit(self._recursion_limit)
      self._recursion_limit = None

  def Run(self, function, argument):
    """Return function(argument), or raise its exception."""
    outcome = {}
    done = threading.Event()

    def _Target():
      try:
        try:
          outcome['result'] = function(argument)
        except RecursionError:
          self._RaiseLimit()
          outcome['result'] = function(argument)
      except BaseException as exc:  # pylint: disable=broad-except
        outcome['error'] = exc
      finally:
        with self._lock:
          self._Leave()
        done.set()

    # Not a daemon: exiting while LibCST's native code runs, for example after a
    # KeyboardInterrupt, would abort the process in Python 3.9.
    thread = threading.Thread(target=_Target)
    with self._lock:
      stack_size = threading.stack_size()
      self._active += 1
      try:
        threading.stack_size(_STACK_SIZE)
        thread.start()
      except (RuntimeError, ValueError, MemoryError):
        # No threads or not enough address space: use the stack that is there.
        self._Leave()
        thread = None
      finally:
        threading.stack_size(stack_size)
    if thread is None:
      return function(argument)
    # Interrupting join() makes Python 3.9 and 3.10 forget the running thread.
    done.wait()
    thread.join()
    try:
      if 'error' in outcome:
        raise outcome['error']
      return outcome['result']
    finally:
      outcome.clear()  # Don't keep a reference cycle with the traceback.


_deep_stack = _DeepStack()


def _WithDeepStack(function):
  """Decorate a function of one argument to run on a deep stack."""

  @functools.wraps(function)
  def _Wrapper(argument):
    return _deep_stack.Run(function, argument)

  return _Wrapper


def _LossyParseError(state):
  """Create an error that points at the first line that LibCST changed."""
  return SyntaxError('LibCST could not preserve the original source',
                     ('<unknown>', state.lost_line, 1, None))


def _Emit(module, source=None, losable=_LOSABLE_WHITESPACE_OR_BACKSLASH):
  """Generate module's code once, recording its tokens and node spans."""
  state = _Emissions(module, source, losable)
  module._codegen(state)
  state.Finish()
  return state


def _ParseAndCompare(code, source, losable=_LOSABLE_WHITESPACE_OR_BACKSLASH):
  """Parse code and compare the result with source, except for losable parts."""
  try:
    module = cst.parse_module(code)
    state = _Emit(module, source, losable)
    if state.lost_line is None:
      return module, state
    # LibCST (1.9.0 and 1.10.0) can omit indented module-footer comments. Giving
    # those comments a following statement makes them leading_lines instead.
    # Remove only that synthetic statement, then verify exact reconstruction.
    envelope = cst.parse_module(code + 'pass\n')
  except (AttributeError, cst.CSTLogicError) as exc:
    # LibCST (1.9.0 and 1.10.0) fails to validate a line break after the 'async'
    # of a comprehension, and adjacent template strings.
    raise SyntaxError('LibCST could not represent the source: %s' % exc,
                      ('<unknown>', 1, 1, None)) from exc
  sentinel = envelope.body[-1]
  if not (isinstance(sentinel, cst.SimpleStatementLine) and
          len(sentinel.body) == 1 and isinstance(sentinel.body[0], cst.Pass)):
    raise _LossyParseError(state)
  module = envelope.with_changes(
      body=envelope.body[:-1], footer=sentinel.leading_lines)
  state = _Emit(module, source, losable)
  if state.lost_line is not None:
    raise _LossyParseError(state)
  return module, state


def _FirstIndentation(match):
  """Return the indentation that counts for lines joined by backslashes."""
  for line in match.group().split('\\'):
    indentation = line.lstrip('\r\n').rpartition('\f')[2]
    if indentation:
      return indentation
  return ''


def _SimplifyIndentation(code):
  """Remove what LibCST (1.9.0 and 1.10.0) can't handle in front of statements.

  These are lines with nothing but a backslash, and form feeds, which reset the
  indentation. Lines in strings can't be told apart here, but since the result
  is compared with the source, they only cause an error.
  """
  code = _BACKSLASH_LINES.sub(_FirstIndentation, code)
  return _INDENT_BEFORE_FORM_FEED.sub('', code)


def _ParseLossless(code):
  """Parse source; return the module and its emissions, which match exactly."""
  try:
    simplified = _SimplifyIndentation(code)
    if simplified == code:
      return _ParseAndCompare(code, code)
    try:
      return _ParseAndCompare(simplified, code)
    except (cst.ParserSyntaxError, SyntaxError):
      # The change could have affected a string. But LibCST 1.9.0 gets the
      # indentation wrong after a backslash, so it must not lose one now.
      return _ParseAndCompare(code, code, _LOSABLE_WHITESPACE)
  except UnicodeEncodeError as exc:
    # A lone surrogate, which can't be passed to LibCST's native parser.
    line = code.count('\n', 0, exc.start) + 1
    column = exc.start - (code.rfind('\n', 0, exc.start) + 1)
    raise SyntaxError('source is not valid Unicode: ' + exc.reason,
                      ('<unknown>', line, column + 1, None)) from exc
  except cst.ParserSyntaxError as exc:
    lines = code.splitlines(keepends=True)
    line = exc.raw_line
    text = lines[line - 1] if 0 < line <= len(lines) else ''
    raise SyntaxError(exc.message,
                      ('<unknown>', line, exc.raw_column + 1, text)) from exc
  except cst.CSTValidationError as exc:
    raise SyntaxError(
        str(exc),
        ('<unknown>', 1, 1, next(iter(code.splitlines()), ''))) from exc


@_WithDeepStack
def ParseModule(code):
  """Parse source with LibCST and expose conventional SyntaxError positions."""
  return _ParseLossless(_EndWithNewline(code))[0]


@_WithDeepStack
def ParseCode(code):
  """Parse source and lower it to a layout tree."""
  return _Lower(*_ParseLossless(_EndWithNewline(code)))


def _EndWithNewline(code):
  return code if code.endswith('\n') else code + '\n'


@_WithDeepStack
def LowerModule(module):
  """Lower a LibCST module, which is not modified, to a layout tree."""
  if not isinstance(module, cst.Module):
    raise TypeError('FormatTree requires a libcst.Module')
  # An implicit final newline must be represented in the layout just as for
  # FormatCode.
  module = module.with_changes(has_trailing_newline=True)
  return _Lower(module, _Emit(module))


def _Lower(module, state):
  if state.shared_nodes:
    # Hand-built CSTs can reuse immutable nodes in several source positions.
    # Parsed modules normally have unique identities; clone only when needed.
    module = module.deep_clone()
    state = _Emit(module)
  state._AddLeaf(token.ENDMARKER, '')
  try:
    result = _Lowering(state).Lower(module)
  except UnsupportedSyntaxError as exc:
    exc.filename = '<unknown>'
    if exc.lineno is None:
      exc.lineno, exc.offset = 1, 1
    raise
  if list(result.leaves()) != state.leaves:
    raise RuntimeError('LibCST lowering changed token identity or order')
  return result


class _Lowering:
  """Translate typed CST constructs into layout groups, never parse tokens."""

  def __init__(self, state):
    self.tokens = state.leaves
    self.spans = state.spans

  def Span(self, node):
    return self.spans[id(node)]

  def Group(self, name, start, end, parts=(), force=False, flatten=()):
    children = []
    cursor = start
    for part in sorted((p for p in parts if p is not None),
                       key=lambda p: p._start):
      if part._end <= start or part._start >= end:
        continue
      if part._start < cursor or part._end > end:
        raise RuntimeError('Overlapping LibCST layout spans in %s' % name)
      children.extend(self.tokens[cursor:part._start])
      if isinstance(part, Node) and part.type.name in flatten:
        children.extend(part.children)
      else:
        children.append(part)
      cursor = part._end
    children.extend(self.tokens[cursor:end])
    if len(children) == 1 and not force:
      return children[0]
    if not children:
      return None
    result = Node(Kind[name], children)
    result._start, result._end = start, end
    return result

  def Combine(self, name, node, parts=(), force=False, flatten=()):
    return self.Group(name, *self.Span(node), parts, force, flatten)

  def Lower(self, node, tuple_kind='testlist_star_expr'):
    if node is None:
      return None
    if isinstance(node, cst.Module):
      return self.Lower_Module(node)
    if isinstance(node, (cst.MatchValue, cst.MatchSingleton)):
      # These forward the parentheses of the expression that they consist of.
      return self.Lower(node.value)
    start, end = self.Span(node)
    if start == end:
      return None
    method = getattr(self, 'Lower_' + type(node).__name__, None)
    # All expression parentheses are explicit LibCST fields. Preserve each
    # pair as a separate bracket group; this does not inspect source grammar.
    lpar = getattr(node, 'lpar', ())
    rpar = getattr(node, 'rpar', ())
    parens = len(lpar) if isinstance(lpar, (tuple, list)) else 0
    if parens and isinstance(node, (cst.BaseExpression, cst.MatchPattern)):
      inner_start = self.Span(lpar[-1])[1]
      inner_end = self.Span(rpar[0])[0]
      self.spans[id(node)] = (inner_start, inner_end)
      try:
        result = self._LowerCore(
            node, method,
            'testlist_gexp' if isinstance(node, cst.Tuple) else tuple_kind)
      finally:
        self.spans[id(node)] = (start, end)
      for left, right in zip(reversed(lpar), rpar):
        result = self.Group('atom',
                            self.Span(left)[0],
                            self.Span(right)[1], [result], True)
      return result
    return self._LowerCore(node, method, tuple_kind)

  def _LowerCore(self, node, method, tuple_kind):
    if isinstance(node, cst.Tuple):
      return self.Sequence(node, node.elements, tuple_kind)
    if method is not None:
      return method(node)
    if isinstance(node,
                  (cst.Name, cst.Integer, cst.Float, cst.Imaginary,
                   cst.SimpleString, cst.FormattedString, cst.TemplatedString,
                   cst.Ellipsis, cst.Pass, cst.Break, cst.Continue)):
      return self.Combine('atom', node)
    leaf = self.tokens[self.Span(node)[0]]
    raise UnsupportedSyntaxError(
        'No layout rule for LibCST %s' % type(node).__name__,
        ('<unknown>', leaf.lineno, leaf.column + 1, None))

  def Lower_Module(self, node):
    return self.Group('file_input', 0, len(self.tokens),
                      [self.Lower(s) for s in node.body], True)

  def Lower_SimpleStatementLine(self, node):
    return self.Combine('simple_stmt', node, [self.Lower(s) for s in node.body],
                        True)

  Lower_SimpleStatementSuite = Lower_SimpleStatementLine

  def Lower_IndentedBlock(self, node):
    return self.Combine('suite', node, [self.Lower(s) for s in node.body], True)

  def Statement(self, name, node, parts=()):
    start, end = self.Span(node)
    # Semicolons belong to the enclosing simple statement, not its expression.
    semi = getattr(node, 'semicolon', None)
    if isinstance(semi, cst.Semicolon):
      end = self.Span(semi)[0]
    return self.Group(name, start, end, parts)

  def Lower_TypeAlias(self, node):
    return self.Statement('expr_stmt', node, [
        self.Lower(node.name),
        self.TypeParameters(node.type_parameters),
        self.Lower(node.value)
    ])

  def TypeParameters(self, node):
    """Lower the bracketed parameters of a generic definition or alias."""
    if node is None:
      return None
    parts = []
    for param in node.params:
      start, end = self.Span(param)
      if isinstance(param.comma, cst.Comma):
        end = self.Span(param.comma)[0]
      variable = param.param
      if isinstance(variable, cst.TypeVar) and variable.bound:
        part = self.Combine(
            'tname', variable,
            [self.Lower(variable.name),
             self.Lower(variable.bound)])
      else:
        part = self.Combine('star_expr', variable, [self.Lower(variable.name)])
      default = self.Lower(param.default)
      if param.star:
        default = self.Group('star_expr', default._start - 1, default._end,
                             [default])
      parts.append(self.Group('type_param', start, end, [part, default]))
    start, end = self.Span(node)
    inner = self.Group('subscriptlist', start + 1, end - 1, parts)
    return self.Group('trailer', start, end, [inner], True)

  def Lower_Expr(self, node):
    return self.Lower(node.value)

  def Lower_Assign(self, node):
    return self.Statement('expr_stmt', node,
                          [self.Lower(t.target) for t in node.targets] +
                          [self.Lower(node.value)])

  def Lower_AnnAssign(self, node):
    ann = self.Group(
        'annassign',
        self.Span(node.annotation)[0],
        self.Span(node.value or node.annotation)[1],
        [self.Lower(node.annotation.annotation),
         self.Lower(node.value)])
    return self.Statement('expr_stmt', node, [self.Lower(node.target), ann])

  def Lower_AugAssign(self, node):
    return self.Statement(
        'expr_stmt', node,
        [self.Lower(node.target),
         self.Lower(node.value, 'testlist')])

  def Lower_Del(self, node):
    return self.Statement('del_stmt', node,
                          [self.Lower(node.target, 'exprlist')])

  def Lower_Return(self, node):
    return self.Statement('return_stmt', node, [self.Lower(node.value)])

  def Lower_Raise(self, node):
    return self.Statement('raise_stmt', node, [
        self.Lower(node.exc),
        self.Lower(node.cause.item) if node.cause else None
    ])

  def Lower_Assert(self, node):
    return self.Statement(
        'assert_stmt', node,
        [self.Lower(node.test), self.Lower(node.msg)])

  def Lower_Global(self, node):
    return self.Statement('global_stmt', node)

  Lower_Nonlocal = Lower_Global

  def Dotted(self, node):
    if isinstance(node, cst.Attribute):
      return self.Combine(
          'dotted_name',
          node, [self.Dotted(node.value),
                 self.Lower(node.attr)],
          flatten=('dotted_name',))
    return self.Lower(node)

  def Alias(self, node, dotted):
    start, end = self.Span(node)
    if isinstance(node.comma, cst.Comma):
      end = self.Span(node.comma)[0]
    return self.Group('dotted_as_name' if dotted else 'import_as_name', start,
                      end, [
                          self.Dotted(node.name),
                          self.Lower(node.asname.name) if node.asname else None
                      ])

  def Lower_Import(self, node):
    parts = [self.Alias(a, True) for a in node.names]
    names = self.Group('dotted_as_names', parts[0]._start, parts[-1]._end,
                       parts)
    return self.Statement('import_name', node, [names])

  Lower_LazyImport = Lower_Import

  def Lower_ImportFrom(self, node):
    parts = [self.Dotted(node.module)] if node.module else []
    if not isinstance(node.names, cst.ImportStar):
      aliases = [self.Alias(a, False) for a in node.names]
      end = self.Span(node.names[-1])[1]
      parts.append(
          self.Group('import_as_names', aliases[0]._start, end, aliases))
    return self.Statement('import_from', node, parts)

  Lower_LazyImportFrom = Lower_ImportFrom

  def Lower_If(self, node):
    # LibCST nests each 'elif' in the previous clause; one group holds them all.
    parts = []
    clause = node
    while isinstance(clause, cst.If):
      parts.extend([self.Lower(clause.test), self.Lower(clause.body)])
      clause = clause.orelse
    parts.append(self.Lower(clause))
    return self.Combine('if_stmt', node, parts, flatten=('if_stmt',))

  def Lower_Else(self, node):
    return self.Combine('if_stmt', node, [self.Lower(node.body)])

  def Lower_While(self, node):
    return self.Combine(
        'while_stmt',
        node,
        [self.Lower(node.test),
         self.Lower(node.body),
         self.Lower(node.orelse)],
        flatten=('if_stmt',))

  def Asynchronous(self, name, node, parts):
    start, end = self.Span(node)
    if node.asynchronous:
      inner = self.Group(
          name,
          self.Span(node.asynchronous)[1],
          end,
          parts,
          flatten=('if_stmt',))
      return self.Group('async_stmt', start, end, [inner])
    return self.Group(name, start, end, parts, flatten=('if_stmt',))

  def Lower_For(self, node):
    return self.Asynchronous('for_stmt', node, [
        self.Lower(node.target, 'exprlist'),
        self.Lower(node.iter),
        self.Lower(node.body),
        self.Lower(node.orelse)
    ])

  def Lower_With(self, node):
    items = []
    for item in node.items:
      start, end = self.Span(item)
      if isinstance(item.comma, cst.Comma):
        end = self.Span(item.comma)[0]
      items.append(
          self.Group('asexpr_test', start, end, [
              self.Lower(item.item),
              self.Lower(item.asname.name) if item.asname else None
          ]))
    if node.lpar is not cst.MaybeSentinel.DEFAULT:
      # Parenthesized with-items are a comma-separated bracket container.
      inner = self.Group('testlist_gexp', items[0]._start,
                         self.Span(node.items[-1])[1], items)
      items = [
          self.Group('atom',
                     self.Span(node.lpar)[0],
                     self.Span(node.rpar)[1], [inner])
      ]
    return self.Asynchronous('with_stmt', node, items + [self.Lower(node.body)])

  def Lower_Try(self, node):
    parts = [self.Lower(node.body)]
    for handler in node.handlers:
      s, e = self.Span(handler)
      colon = self.Span(handler.body)[0] - 1
      parts.append(
          self.Group('except_clause', s, colon, [
              self.Lower(handler.type),
              self.Lower(handler.name.name) if handler.name else None
          ]))
      parts.append(self.Lower(handler.body))
    parts.extend([self.Lower(node.orelse), self.Lower(node.finalbody)])
    return self.Combine('try_stmt', node, parts, flatten=('if_stmt',))

  Lower_TryStar = Lower_Try

  def Lower_Finally(self, node):
    return self.Combine('if_stmt', node, [self.Lower(node.body)])

  def Parameters(self, node, kind='typedargslist'):
    params = list(node.posonly_params) + list(node.params)
    if isinstance(node.star_arg, cst.Param):
      params.append(node.star_arg)
    params.extend(node.kwonly_params)
    if node.star_kwarg:
      params.append(node.star_kwarg)
    parts = []
    for param in params:
      if param.annotation:
        # The annotation of *args has never been subject to split penalties.
        part = self.Group(
            'tname_star' if param is node.star_arg else 'tname',
            self.Span(param.name)[0],
            self.Span(param.annotation)[1],
            [self.Lower(param.name),
             self.Lower(param.annotation.annotation)])
        parts.append(part)
      else:
        parts.append(self.Lower(param.name))
      if param.default:
        parts.append(self.Lower(param.default))
    return self.Combine(kind, node, parts)

  def Lower_FunctionDef(self, node):
    params = self.Parameters(node.params)
    left = self.Span(node.type_parameters or node.name)[1]
    right = self.Span(node.params)[1] + 1
    parameters = self.Group('parameters', left, right, [params], True)
    parts = [
        self.Lower(node.name),
        self.TypeParameters(node.type_parameters), parameters,
        self.Lower(node.returns.annotation) if node.returns else None,
        self.Lower(node.body)
    ]
    start, end = self.Span(node)
    def_start = self.Span(node.name)[0] - 1
    result = self.Group('funcdef', def_start, end, parts, True)
    if node.asynchronous:
      result = self.Group('async_funcdef' if node.decorators else 'async_stmt',
                          self.Span(node.asynchronous)[0], end, [result])
    if node.decorators:
      decorators = [self.Lower(d) for d in node.decorators]
      deco = self.Group('decorators', decorators[0]._start, decorators[-1]._end,
                        decorators)
      result = self.Group('decorated', start, end, [deco, result])
    return result

  def Lower_ClassDef(self, node):
    args = [self.Argument(a) for a in tuple(node.bases) + tuple(node.keywords)]
    parts = [
        self.Lower(node.name),
        self.TypeParameters(node.type_parameters),
        self.Lower(node.body)
    ]
    if args:
      parts.append(
          self.Group(
              'arglist', args[0]._start,
              self.Span((tuple(node.bases) + tuple(node.keywords))[-1])[1],
              args))
    start, end = self.Span(node)
    result = self.Group('classdef',
                        self.Span(node.name)[0] - 1, end, parts, True)
    if node.decorators:
      decorators = [self.Lower(d) for d in node.decorators]
      deco = self.Group('decorators', decorators[0]._start, decorators[-1]._end,
                        decorators)
      result = self.Group('decorated', start, end, [deco, result])
    return result

  def Lower_Decorator(self, node):
    return self.Combine('decorator', node, [self.Lower(node.decorator)])

  def Lower_Lambda(self, node):
    return self.Combine(
        'lambdef', node,
        [self.Parameters(node.params, 'varargslist'),
         self.Lower(node.body)])

  def Lower_IfExp(self, node):
    return self.Combine(
        'test', node,
        [self.Lower(node.body),
         self.Lower(node.test),
         self.Lower(node.orelse)])

  def Lower_NamedExpr(self, node):
    return self.Combine('namedexpr_test', node,
                        [self.Lower(node.target),
                         self.Lower(node.value)])

  def Lower_Yield(self, node):
    if isinstance(node.value, cst.From):
      arg = self.Combine('yield_arg', node.value, [self.Lower(node.value.item)])
    else:
      arg = self.Lower(node.value)
    return self.Combine('yield_expr', node, [arg])

  def Lower_Await(self, node):
    return self.Combine(
        'power', node, [self.Lower(node.expression)], flatten=('power',))

  _binary_roles = {
      cst.Add: 'arith_expr',
      cst.Subtract: 'arith_expr',
      cst.Multiply: 'term',
      cst.Divide: 'term',
      cst.FloorDivide: 'term',
      cst.Modulo: 'term',
      cst.MatrixMultiply: 'term',
      cst.LeftShift: 'shift_expr',
      cst.RightShift: 'shift_expr',
      cst.BitOr: 'expr',
      cst.BitXor: 'xor_expr',
      cst.BitAnd: 'and_expr',
      cst.Power: 'power',
      cst.And: 'and_test',
      cst.Or: 'or_test',
  }

  def Lower_BinaryOperation(self, node):
    role = self._binary_roles[type(node.operator)]
    # Left-associative operator chains share one formatting precedence group.
    return self.Extend(role, node, self.Lower(node.left),
                       self.Lower(node.right))

  def Extend(self, role, node, left, right):
    """Group left and right, or append to left if it is such a group already.

    LibCST nests chains to the left. Growing one group in place keeps a chain
    flat without copying its children for every link.
    """
    if not isinstance(left, Node) or left.type.name != role:
      return self.Combine(role, node, [left, right])
    for child in self.tokens[left._end:right._start]:
      left.append_child(child)
    left.append_child(right)
    left._end = right._end
    return left

  Lower_BooleanOperation = Lower_BinaryOperation

  def Lower_UnaryOperation(self, node):
    return self.Combine(
        'not_test' if isinstance(node.operator, cst.Not) else 'factor', node,
        [self.Lower(node.expression)])

  def Lower_Comparison(self, node):
    parts = [self.Lower(node.left)]
    for comparison in node.comparisons:
      op = comparison.operator
      if isinstance(op, (cst.NotIn, cst.IsNot)):
        parts.append(self.Combine('comp_op', op))
      parts.append(self.Lower(comparison.comparator))
    return self.Combine('comparison', node, parts)

  def Argument(self, node):
    s, e = self.Span(node)
    if isinstance(node.comma, cst.Comma):
      e = self.Span(node.comma)[0]
    value = self.Lower(node.value)
    # An unparenthesized generator or walrus has an argument context, not an
    # extra context of its own.
    if isinstance(node.value,
                  (cst.GeneratorExp, cst.NamedExpr)) and not node.value.lpar:
      value = self.Group('argument', value._start, value._end,
                         value.children if isinstance(value, Node) else [value])
    return self.Group('argument', s, e, [self.Lower(node.keyword), value])

  def Lower_Call(self, node):
    base = self.Lower(node.func)
    s, e = self.Span(node)
    args = [self.Argument(a) for a in node.args]
    part = self.Group('arglist', base._end + 1, e - 1, args)
    trailer = self.Group('trailer', base._end, e, [part], True)
    return self.Extend('power', node, base, trailer)

  def Lower_Attribute(self, node):
    base = self.Lower(node.value)
    trailer = self.Group('trailer', base._end,
                         self.Span(node)[1], [self.Lower(node.attr)], True)
    return self.Extend('power', node, base, trailer)

  def Lower_Subscript(self, node):
    base = self.Lower(node.value)
    slices = [self.Lower(s.slice) for s in node.slice]
    args = self.Group('subscriptlist',
                      self.Span(node.lbracket)[1],
                      self.Span(node.rbracket)[0], slices)
    trailer = self.Group('trailer', base._end, self.Span(node)[1], [args], True)
    return self.Extend('power', node, base, trailer)

  def Lower_Index(self, node):
    value = self.Lower(node.value)
    if isinstance(node.value, cst.NamedExpr) and not node.value.lpar:
      return self.Combine('subscript', node, value.children)
    return self.Combine('star_expr', node, [value]) if node.star else value

  def Lower_Slice(self, node):
    parts = [self.Lower(node.lower), self.Lower(node.upper)]
    if isinstance(node.second_colon, cst.Colon):
      parts.append(
          self.Group('sliceop',
                     self.Span(node.second_colon)[0],
                     self.Span(node)[1], [self.Lower(node.step)]))
    return self.Combine('subscript', node, parts)

  def Sequence(self, node, elements, role):
    parts = []
    for element in elements:
      if isinstance(element, cst.StarredElement):
        s, e = self.Span(element)
        if isinstance(element.comma, cst.Comma):
          e = self.Span(element.comma)[0]
        part = self.Group('star_expr', s, e, [self.Lower(element.value)])
      else:
        part = self.Lower(element.value)
      parts.append(part)
    return self.Combine(role, node, parts)

  def Container(self, node, role, parts, flatten=()):
    s, e = self.Span(node)
    inner = self.Group(role, s + 1, e - 1, parts, flatten=flatten)
    return self.Group('atom', s, e, [inner], True)

  def Lower_List(self, node):
    parts = [self.Element(e) for e in node.elements]
    return self.Container(node, 'listmaker', parts)

  def Element(self, node):
    s, e = self.Span(node)
    if isinstance(node.comma, cst.Comma):
      e = self.Span(node.comma)[0]
    if isinstance(node, cst.StarredElement):
      return self.Group('star_expr', s, e, [self.Lower(node.value)])
    return self.Lower(node.value)

  Lower_StarredElement = Element

  def Lower_Set(self, node):
    return self.Container(
        node,
        'dictsetmaker', [self.Element(e) for e in node.elements],
        flatten=('namedexpr_test',))

  def Lower_Dict(self, node):
    parts = []
    for element in node.elements:
      if isinstance(element, cst.DictElement):
        parts.extend([self.Lower(element.key), self.Lower(element.value)])
      else:
        parts.append(self.Lower(element.value))
    return self.Container(node, 'dictsetmaker', parts)

  def CompFor(self, node):
    suffix = self.CompFor(node.inner_for_in) if node.inner_for_in else None
    for cond in reversed(node.ifs):
      end = suffix._end if suffix else self.Span(cond)[1]
      suffix = self.Group('comp_if',
                          self.Span(cond)[0], end,
                          [self.Lower(cond.test), suffix])
    return self.Combine(
        'comp_for', node,
        [self.Lower(node.target, 'exprlist'),
         self.Lower(node.iter), suffix])

  def Lower_ListComp(self, node):
    return self.Container(
        node, 'listmaker',
        [self.Lower(node.elt), self.CompFor(node.for_in)])

  def Lower_SetComp(self, node):
    return self.Container(
        node, 'dictsetmaker',
        [self.Lower(node.elt), self.CompFor(node.for_in)])

  def Lower_DictComp(self, node):
    return self.Container(node, 'dictsetmaker', [
        self.Lower(node.key),
        self.Lower(node.value),
        self.CompFor(node.for_in)
    ])

  def Lower_StarredDictComp(self, node):
    return self.Container(node, 'dictsetmaker',
                          [self.Lower(node.value),
                           self.CompFor(node.for_in)])

  def Lower_GeneratorExp(self, node):
    return self.Combine(
        'testlist_gexp', node,
        [self.Lower(node.elt), self.CompFor(node.for_in)])

  def Lower_ConcatenatedString(self, node):
    parts = []
    part = node
    while isinstance(part, cst.ConcatenatedString):
      parts.append(self.Lower(part.left))
      part = part.right
    parts.append(self.Lower(part))
    return self.Combine('atom', node, parts)

  def Lower_Match(self, node):
    return self.Combine('match_stmt', node,
                        [self.Lower(node.subject, 'subject_expr')] +
                        [self.Lower(case) for case in node.cases])

  def Lower_MatchCase(self, node):
    parts = [self.Pattern(node.pattern), self.Lower(node.body)]
    if node.guard:
      parts.append(
          self.Group('guard',
                     self.Span(node.guard)[0] - 1,
                     self.Span(node.guard)[1], [self.Lower(node.guard)]))
    return self.Combine('case_block', node, parts)

  def Pattern(self, node, kind=Kind.pattern):
    """Lower a pattern whose 'as' has a context other than asexpr_test."""
    result = self.Lower(node)
    if isinstance(node, cst.MatchAs) and not node.lpar and isinstance(
        result, Node):
      result.type = kind
    return result

  def Lower_MatchAs(self, node):
    return self.Combine('asexpr_test', node,
                        [self.Lower(node.pattern),
                         self.Lower(node.name)])

  def Lower_MatchOr(self, node):
    return self.Combine('expr', node,
                        [self.Lower(e.pattern) for e in node.patterns])

  def Lower_MatchStar(self, node):
    start, end = self.Span(node)
    if isinstance(node.comma, cst.Comma):
      end = self.Span(node.comma)[0]
    return self.Group('star_expr', start, end, [self.Lower(node.name)])

  def Lower_MatchList(self, node):
    if node.lbracket is None:
      return self.Combine('patterns', node, [
          self.Lower(p)
          if isinstance(p, cst.MatchStar) else self.Pattern(p.value)
          for p in node.patterns
      ])
    parts = [
        self.Lower(p if isinstance(p, cst.MatchStar) else p.value)
        for p in node.patterns
    ]
    return self.Container(node, 'listmaker', parts)

  def Lower_MatchTuple(self, node):
    return self.Combine('testlist_gexp', node, [
        self.Lower(p if isinstance(p, cst.MatchStar) else p.value)
        for p in node.patterns
    ])

  def Lower_MatchMapping(self, node):
    parts = []
    for element in node.elements:
      parts.extend([self.Lower(element.key), self.Lower(element.pattern)])
    if node.rest:
      parts.append(self.Lower(node.rest))
    return self.Container(node, 'dictsetmaker', parts)

  def Lower_MatchClass(self, node):
    base = self.Lower(node.cls)
    parts = [
        self.Lower(p) if isinstance(p, cst.MatchStar) else self.Pattern(
            p.value, Kind.argument) for p in node.patterns
    ]
    for kw in node.kwds:
      s, e = self.Span(kw)
      if isinstance(kw.comma, cst.Comma):
        e = self.Span(kw.comma)[0]
      parts.append(
          self.Group(
              'argument', s, e,
              [self.Lower(kw.key), self.Lower(kw.pattern)]))
    s, e = self.Span(node)
    args = self.Group('arglist', base._end + 1, e - 1, parts)
    return self.Extend('power', node, base,
                       self.Group('trailer', base._end, e, [args], True))
