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
# clauses without 'as', form feeds in front of statements, and some backslashes.
_LOSABLE_WHITESPACE = re.compile(r'[ \t\f]|\\\r?\n')
_BACKSLASH_LINE = re.compile(r'^(?:([ \t\f]+)\\\r?\n[ \t\f]*|\\\r?\n)(?!\Z)',
                             re.MULTILINE)
_INDENT_BEFORE_FORM_FEED = re.compile(r'^[ \t\f]*\f', re.MULTILINE)
_TRIVIA_NODES = frozenset({cst.Comment, cst.EmptyLine, cst.SimpleWhitespace})
_NUMBER_NODES = frozenset({cst.Integer, cst.Float, cst.Imaginary})
_STRING_NODES = frozenset(
    {cst.SimpleString, cst.FormattedString, cst.TemplatedString})
_NO_CONTEXT = nullcontext()
_WORD_OR_SPACE = re.compile(r'\s+|\w+')
_NAME_TYPES = {'async': token.ASYNC, 'await': token.AWAIT}


def _BlankBackslashLines(text):
  """Empty the lines that hold nothing but a backslash."""
  if '\\' not in text:
    return text
  return '\n'.join(
      '' if line.strip() == '\\' else line for line in text.split('\n'))


def _SplitPrefix(text):
  """Split off the whole lines in front of a statement.

  Returns:
    The empty lines and comments, and the rest: the indentation, or everything
    from a backslash that continues to the statement.
  """
  # Outside of a comment, there is nothing but whitespace and backslashes.
  end_of_comments = text.find('\n', text.rfind('#')) + 1 if '#' in text else 0
  lines = _BlankBackslashLines(text[:end_of_comments])
  rest = text[end_of_comments:]
  backslash = rest.find('\\')
  if backslash < 0:
    end = rest.rfind('\n') + 1
    return lines + rest[:end], rest[end:]
  end = rest.rfind('\n', 0, backslash) + 1
  return lines + rest[:end], rest[backslash:]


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

  def __init__(self, module, source=None):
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
    self.offset = 0
    self.lost_line = None

  def _restore_whitespace(self, value):
    """Emit the source's whitespace up to value if LibCST left it out."""
    source, end = self.source, self.offset
    while not source.startswith(value, end):
      match = _LOSABLE_WHITESPACE.match(source, end)
      if match is None:
        self.lost_line = self.line
        self.source = None
        return
      end = match.end()
    self._skip_to(end)
    self.offset = end + len(value)

  def _skip_to(self, end):
    lost = self.source[self.offset:end]
    if lost:
      self.tokens.append(lost)
      self.pending += lost
      self._position(lost)
      self.offset = end

  def finish(self):
    """Check that nothing but whitespace is left of the source."""
    if self.source is None:
      return
    end = self.offset
    while end < len(self.source):
      match = _LOSABLE_WHITESPACE.match(self.source, end)
      if match is None:
        self.lost_line = self.line
        return
      end = match.end()
    self._skip_to(end)

  def before_codegen(self, node):
    if id(node) in self.starts:
      self.shared_nodes = True
    self.stack.append(node)
    self.starts[id(node)] = len(self.leaves)

  def after_codegen(self, node):
    self.spans[id(node)] = (self.starts[id(node)], len(self.leaves))
    self.stack.pop()

  def _position(self, text):
    if '\n' in text:
      self.line += text.count('\n')
      self.column = len(text.rsplit('\n', 1)[-1])
    else:
      self.column += len(text)

  def _leaf(self, kind, text, position=None):
    # A string leaf is created after its (possibly multi-line) text has been
    # emitted, so its start is passed in instead of being the current position.
    position = position or (self.line, self.column)
    if self.pending_indent is not None:
      # Whole lines in front of the first statement belong to the indent.
      indent, self.pending_indent = self.pending_indent, None
      indent.prefix, self.pending = _SplitPrefix(self.pending)
      indent.lineno = position[0] - self.pending.count('\n')
      indent.column = 0
    elif self.pending_dedents and kind != token.DEDENT:
      # Dedents precede the next token. The first one holds all comments in
      # between, whatever their indentation; AttachComments distributes them.
      if '#' in self.pending:
        prefix, rest = _SplitPrefix(self.pending)
        if '\\' not in rest:
          prefix, rest = prefix + rest, ''
        self.pending_dedents[0].prefix, self.pending = prefix, rest
        position_of_dedent = (position[0] - rest.count('\n'), position[1])
      else:
        position_of_dedent = position
      for dedent in self.pending_dedents:
        dedent.lineno, dedent.column = position_of_dedent
      self.pending_dedents = []
    elif '#' in self.pending and '\\' in self.pending and (
        not self.leaves or self.leaves[-1].type == token.NEWLINE):
      self.pending = ''.join(_SplitPrefix(self.pending))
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
      elif self.opaque:
        self.lost_line, self.source = self.line, None
      else:
        self._restore_whitespace(value)
    self.tokens.append(value)
    if self.opaque:
      self._position(value)
      return
    # LibCST's node classes are final, and isinstance is slow for them.
    owner = type(self.stack[-1]) if self.stack else None
    if owner in _TRIVIA_NODES:
      self.pending += value
    elif owner is cst.Name:
      self._leaf(_NAME_TYPES.get(value, token.NAME), value)
    elif owner is cst.Newline:
      # Only a statement/block header's trailing newline ends a logical line.
      if (len(self.stack) >= 3 and
          type(self.stack[-2]) is cst.TrailingWhitespace and
          type(self.stack[-3]) is not cst.ParenthesizedWhitespace):
        self._leaf(token.NEWLINE, value)
      else:
        self.pending += value
    elif not value.strip():
      self.pending += value
    elif owner in _NUMBER_NODES:
      self._leaf(token.NUMBER, value)
    else:
      for kind, text in _SplitFragment(value):
        if kind is None:
          self.pending += text
        else:
          self._leaf(kind, text)
        self._position(text)
      return
    self._position(value)

  def add_indent_tokens(self):
    for indent in self.indent_tokens:
      self.add_token(indent)

  def increase_indent(self, value):
    super().increase_indent(value)
    self.pending_indent = self._leaf(token.INDENT, ''.join(self.indent_tokens),
                                     (self.line, 0))

  def decrease_indent(self):
    super().decrease_indent()
    self._leaf(token.DEDENT, '', (self.line, self.column))

  def record_syntactic_position(self, node, **kwargs):
    if type(node) in _STRING_NODES and not self.opaque:
      return self._string()
    return _NO_CONTEXT

  @contextmanager
  def _string(self):
    """Combine the tokens emitted in this context to a single string leaf."""
    if self.source is not None:
      end = self.offset
      match = _LOSABLE_WHITESPACE.match(self.source, end)
      while match:
        end = match.end()
        match = _LOSABLE_WHITESPACE.match(self.source, end)
      self._skip_to(end)
    start = len(self.tokens)
    position = (self.line, self.column)
    self.opaque += 1
    try:
      yield
    finally:
      self.opaque -= 1
    self._leaf(token.STRING, ''.join(self.tokens[start:]), position)


# LibCST nests 'elif' clauses, operator chains, method chains and implicitly
# concatenated strings. Its native parser and its code generator are recursive,
# although such source is flat for the layout engine. A few hundred links, as
# found in generated code, exceed Python's default recursion limit, and a few
# thousand overflow the usual stack, which ends the process.
# Python 3.12 and 3.13 have a fixed limit of their own, which allows for about
# 5000 nested nodes.
_RECURSION_LIMIT = 50000
_STACK_SIZE = 256 * 1024 * 1024  # Only reserved; memory is used on demand.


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

    thread = threading.Thread(target=_Target, daemon=True)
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


def _Emit(module, source=None):
  """Generate module's code once, recording its tokens and node spans."""
  state = _Emissions(module, source)
  module._codegen(state)
  state.finish()
  return state


def _ParseAndCompare(code, source):
  """Parse code and compare the result with source, except for whitespace."""
  try:
    module = cst.parse_module(code)
    state = _Emit(module, source)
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
  state = _Emit(module, source)
  if state.lost_line is not None:
    raise _LossyParseError(state)
  return module, state


def _SimplifyIndentation(code):
  """Remove what LibCST (1.9.0 and 1.10.0) can't handle in front of statements.

  These are lines with nothing but a backslash, where the indentation in front
  of the first backslash counts, and form feeds, which reset the indentation.
  Lines in strings can't be told apart here, but since the result is compared
  with the source, they only cause an error.
  """
  code = _INDENT_BEFORE_FORM_FEED.sub('', code)
  simplified = _BACKSLASH_LINE.sub(r'\1', code)
  while simplified != code:
    code, simplified = simplified, _BACKSLASH_LINE.sub(r'\1', simplified)
  return code


def _ParseLossless(code):
  """Parse source; return the module and its emissions, which match exactly."""
  try:
    try:
      return _ParseAndCompare(code, code)
    except (cst.ParserSyntaxError, SyntaxError):
      simplified = _SimplifyIndentation(code)
      if simplified == code:
        raise
      try:
        return _ParseAndCompare(simplified, code)
      except (cst.ParserSyntaxError, SyntaxError):
        pass
      raise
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


def _DropFinalContinuations(state):
  """Drop backslashes that only continue to the empty end of the file.

  They are valid if an empty line follows, but formatting removes that line.
  """
  state.pending = _BlankBackslashLines(state.pending)
  if state.pending.strip():
    return
  for leaf in reversed(state.leaves):
    if leaf.type == token.NEWLINE:
      if '\\' in leaf.prefix and '#' not in leaf.prefix:
        leaf.prefix = ''
      return


def _Lower(module, state):
  if state.shared_nodes:
    # Hand-built CSTs can reuse immutable nodes in several source positions.
    # Parsed modules normally have unique identities; clone only when needed.
    module = module.deep_clone()
    state = _Emit(module)
  _DropFinalContinuations(state)
  state._leaf(token.ENDMARKER, '')
  try:
    result = _Lowering(state).lower(module)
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

  def span(self, node):
    return self.spans[id(node)]

  def group(self, name, start, end, parts=(), force=False, flatten=()):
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

  def combine(self, name, node, parts=(), force=False, flatten=()):
    return self.group(name, *self.span(node), parts, force, flatten)

  def lower(self, node, tuple_kind='testlist_star_expr'):
    if node is None:
      return None
    if isinstance(node, cst.Module):
      return self.lower_Module(node)
    if isinstance(node, (cst.MatchValue, cst.MatchSingleton)):
      # These forward the parentheses of the expression that they consist of.
      return self.lower(node.value)
    start, end = self.span(node)
    if start == end:
      return None
    method = getattr(self, 'lower_' + type(node).__name__, None)
    # All expression parentheses are explicit LibCST fields. Preserve each
    # pair as a separate bracket group; this does not inspect source grammar.
    lpar = getattr(node, 'lpar', ())
    rpar = getattr(node, 'rpar', ())
    parens = len(lpar) if isinstance(lpar, (tuple, list)) else 0
    if parens and isinstance(node, (cst.BaseExpression, cst.MatchPattern)):
      inner_start = self.span(lpar[-1])[1]
      inner_end = self.span(rpar[0])[0]
      self.spans[id(node)] = (inner_start, inner_end)
      try:
        result = self._lower_core(
            node, method,
            'testlist_gexp' if isinstance(node, cst.Tuple) else tuple_kind)
      finally:
        self.spans[id(node)] = (start, end)
      for left, right in zip(reversed(lpar), rpar):
        result = self.group('atom',
                            self.span(left)[0],
                            self.span(right)[1], [result], True)
      return result
    return self._lower_core(node, method, tuple_kind)

  def _lower_core(self, node, method, tuple_kind):
    if isinstance(node, cst.Tuple):
      return self.sequence(node, node.elements, tuple_kind)
    if method is not None:
      return method(node)
    if isinstance(node,
                  (cst.Name, cst.Integer, cst.Float, cst.Imaginary,
                   cst.SimpleString, cst.FormattedString, cst.TemplatedString,
                   cst.Ellipsis, cst.Pass, cst.Break, cst.Continue)):
      return self.combine('atom', node)
    leaf = self.tokens[self.span(node)[0]]
    raise UnsupportedSyntaxError(
        'No layout rule for LibCST %s' % type(node).__name__,
        ('<unknown>', leaf.lineno, leaf.column + 1, None))

  def lower_Module(self, node):
    return self.group('file_input', 0, len(self.tokens),
                      [self.lower(s) for s in node.body], True)

  def lower_SimpleStatementLine(self, node):
    return self.combine('simple_stmt', node, [self.lower(s) for s in node.body],
                        True)

  lower_SimpleStatementSuite = lower_SimpleStatementLine

  def lower_IndentedBlock(self, node):
    return self.combine('suite', node, [self.lower(s) for s in node.body], True)

  def statement(self, name, node, parts=()):
    start, end = self.span(node)
    # Semicolons belong to the enclosing simple statement, not its expression.
    semi = getattr(node, 'semicolon', None)
    if isinstance(semi, cst.Semicolon):
      end = self.span(semi)[0]
    return self.group(name, start, end, parts)

  def lower_TypeAlias(self, node):
    return self.statement('expr_stmt', node, [
        self.lower(node.name),
        self.type_parameters(node.type_parameters),
        self.lower(node.value)
    ])

  def type_parameters(self, node):
    """Lower the bracketed parameters of a generic definition or alias."""
    if node is None:
      return None
    parts = []
    for param in node.params:
      start, end = self.span(param)
      if isinstance(param.comma, cst.Comma):
        end = self.span(param.comma)[0]
      variable = param.param
      if isinstance(variable, cst.TypeVar) and variable.bound:
        part = self.combine(
            'tname', variable,
            [self.lower(variable.name),
             self.lower(variable.bound)])
      else:
        part = self.combine('star_expr', variable, [self.lower(variable.name)])
      default = self.lower(param.default)
      if param.star:
        default = self.group('star_expr', default._start - 1, default._end,
                             [default])
      parts.append(self.group('type_param', start, end, [part, default]))
    start, end = self.span(node)
    inner = self.group('subscriptlist', start + 1, end - 1, parts)
    return self.group('trailer', start, end, [inner], True)

  def lower_Expr(self, node):
    return self.lower(node.value)

  def lower_Assign(self, node):
    return self.statement('expr_stmt', node,
                          [self.lower(t.target) for t in node.targets] +
                          [self.lower(node.value)])

  def lower_AnnAssign(self, node):
    ann = self.group(
        'annassign',
        self.span(node.annotation)[0],
        self.span(node.value or node.annotation)[1],
        [self.lower(node.annotation.annotation),
         self.lower(node.value)])
    return self.statement('expr_stmt', node, [self.lower(node.target), ann])

  def lower_AugAssign(self, node):
    return self.statement(
        'expr_stmt', node,
        [self.lower(node.target),
         self.lower(node.value, 'testlist')])

  def lower_Del(self, node):
    return self.statement('del_stmt', node,
                          [self.lower(node.target, 'exprlist')])

  def lower_Return(self, node):
    return self.statement('return_stmt', node, [self.lower(node.value)])

  def lower_Raise(self, node):
    return self.statement('raise_stmt', node, [
        self.lower(node.exc),
        self.lower(node.cause.item) if node.cause else None
    ])

  def lower_Assert(self, node):
    return self.statement(
        'assert_stmt', node,
        [self.lower(node.test), self.lower(node.msg)])

  def lower_Global(self, node):
    return self.statement('global_stmt', node)

  lower_Nonlocal = lower_Global

  def dotted(self, node):
    if isinstance(node, cst.Attribute):
      return self.combine(
          'dotted_name',
          node, [self.dotted(node.value),
                 self.lower(node.attr)],
          flatten=('dotted_name',))
    return self.lower(node)

  def alias(self, node, dotted):
    start, end = self.span(node)
    if isinstance(node.comma, cst.Comma):
      end = self.span(node.comma)[0]
    return self.group('dotted_as_name' if dotted else 'import_as_name', start,
                      end, [
                          self.dotted(node.name),
                          self.lower(node.asname.name) if node.asname else None
                      ])

  def lower_Import(self, node):
    parts = [self.alias(a, True) for a in node.names]
    names = self.group('dotted_as_names', parts[0]._start, parts[-1]._end,
                       parts)
    return self.statement('import_name', node, [names])

  lower_LazyImport = lower_Import

  def lower_ImportFrom(self, node):
    parts = [self.dotted(node.module)] if node.module else []
    if not isinstance(node.names, cst.ImportStar):
      aliases = [self.alias(a, False) for a in node.names]
      end = self.span(node.names[-1])[1]
      parts.append(
          self.group('import_as_names', aliases[0]._start, end, aliases))
    return self.statement('import_from', node, parts)

  lower_LazyImportFrom = lower_ImportFrom

  def lower_If(self, node):
    # LibCST nests each 'elif' in the previous clause; one group holds them all.
    parts = []
    clause = node
    while isinstance(clause, cst.If):
      parts.extend([self.lower(clause.test), self.lower(clause.body)])
      clause = clause.orelse
    parts.append(self.lower(clause))
    return self.combine('if_stmt', node, parts, flatten=('if_stmt',))

  def lower_Else(self, node):
    return self.combine('if_stmt', node, [self.lower(node.body)])

  def lower_While(self, node):
    return self.combine(
        'while_stmt',
        node,
        [self.lower(node.test),
         self.lower(node.body),
         self.lower(node.orelse)],
        flatten=('if_stmt',))

  def asynchronous(self, name, node, parts):
    start, end = self.span(node)
    if node.asynchronous:
      inner = self.group(
          name,
          self.span(node.asynchronous)[1],
          end,
          parts,
          flatten=('if_stmt',))
      return self.group('async_stmt', start, end, [inner])
    return self.group(name, start, end, parts, flatten=('if_stmt',))

  def lower_For(self, node):
    return self.asynchronous('for_stmt', node, [
        self.lower(node.target, 'exprlist'),
        self.lower(node.iter),
        self.lower(node.body),
        self.lower(node.orelse)
    ])

  def lower_With(self, node):
    items = []
    for item in node.items:
      start, end = self.span(item)
      if isinstance(item.comma, cst.Comma):
        end = self.span(item.comma)[0]
      items.append(
          self.group('asexpr_test', start, end, [
              self.lower(item.item),
              self.lower(item.asname.name) if item.asname else None
          ]))
    if node.lpar is not cst.MaybeSentinel.DEFAULT:
      # Parenthesized with-items are a comma-separated bracket container.
      inner = self.group('testlist_gexp', items[0]._start,
                         self.span(node.items[-1])[1], items)
      items = [
          self.group('atom',
                     self.span(node.lpar)[0],
                     self.span(node.rpar)[1], [inner])
      ]
    return self.asynchronous('with_stmt', node, items + [self.lower(node.body)])

  def lower_Try(self, node):
    parts = [self.lower(node.body)]
    for handler in node.handlers:
      s, e = self.span(handler)
      colon = self.span(handler.body)[0] - 1
      parts.append(
          self.group('except_clause', s, colon, [
              self.lower(handler.type),
              self.lower(handler.name.name) if handler.name else None
          ]))
      parts.append(self.lower(handler.body))
    parts.extend([self.lower(node.orelse), self.lower(node.finalbody)])
    return self.combine('try_stmt', node, parts, flatten=('if_stmt',))

  lower_TryStar = lower_Try

  def lower_Finally(self, node):
    return self.combine('if_stmt', node, [self.lower(node.body)])

  def parameters(self, node, kind='typedargslist'):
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
        part = self.group(
            'tname_star' if param is node.star_arg else 'tname',
            self.span(param.name)[0],
            self.span(param.annotation)[1],
            [self.lower(param.name),
             self.lower(param.annotation.annotation)])
        parts.append(part)
      else:
        parts.append(self.lower(param.name))
      if param.default:
        parts.append(self.lower(param.default))
    return self.combine(kind, node, parts)

  def lower_FunctionDef(self, node):
    params = self.parameters(node.params)
    left = self.span(node.type_parameters or node.name)[1]
    right = self.span(node.params)[1] + 1
    parameters = self.group('parameters', left, right, [params], True)
    parts = [
        self.lower(node.name),
        self.type_parameters(node.type_parameters), parameters,
        self.lower(node.returns.annotation) if node.returns else None,
        self.lower(node.body)
    ]
    start, end = self.span(node)
    def_start = self.span(node.name)[0] - 1
    result = self.group('funcdef', def_start, end, parts, True)
    if node.asynchronous:
      result = self.group('async_funcdef' if node.decorators else 'async_stmt',
                          self.span(node.asynchronous)[0], end, [result])
    if node.decorators:
      decorators = [self.lower(d) for d in node.decorators]
      deco = self.group('decorators', decorators[0]._start, decorators[-1]._end,
                        decorators)
      result = self.group('decorated', start, end, [deco, result])
    return result

  def lower_ClassDef(self, node):
    args = [self.argument(a) for a in tuple(node.bases) + tuple(node.keywords)]
    parts = [
        self.lower(node.name),
        self.type_parameters(node.type_parameters),
        self.lower(node.body)
    ]
    if args:
      parts.append(
          self.group(
              'arglist', args[0]._start,
              self.span((tuple(node.bases) + tuple(node.keywords))[-1])[1],
              args))
    start, end = self.span(node)
    result = self.group('classdef',
                        self.span(node.name)[0] - 1, end, parts, True)
    if node.decorators:
      decorators = [self.lower(d) for d in node.decorators]
      deco = self.group('decorators', decorators[0]._start, decorators[-1]._end,
                        decorators)
      result = self.group('decorated', start, end, [deco, result])
    return result

  def lower_Decorator(self, node):
    return self.combine('decorator', node, [self.lower(node.decorator)])

  def lower_Lambda(self, node):
    return self.combine(
        'lambdef', node,
        [self.parameters(node.params, 'varargslist'),
         self.lower(node.body)])

  def lower_IfExp(self, node):
    return self.combine(
        'test', node,
        [self.lower(node.body),
         self.lower(node.test),
         self.lower(node.orelse)])

  def lower_NamedExpr(self, node):
    return self.combine('namedexpr_test', node,
                        [self.lower(node.target),
                         self.lower(node.value)])

  def lower_Yield(self, node):
    if isinstance(node.value, cst.From):
      arg = self.combine('yield_arg', node.value, [self.lower(node.value.item)])
    else:
      arg = self.lower(node.value)
    return self.combine('yield_expr', node, [arg])

  def lower_Await(self, node):
    return self.combine(
        'power', node, [self.lower(node.expression)], flatten=('power',))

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

  def lower_BinaryOperation(self, node):
    role = self._binary_roles[type(node.operator)]
    # Left-associative operator chains share one formatting precedence group.
    return self.extend(role, node, self.lower(node.left),
                       self.lower(node.right))

  def extend(self, role, node, left, right):
    """Group left and right, or append to left if it is such a group already.

    LibCST nests chains to the left. Growing one group in place keeps a chain
    flat without copying its children for every link.
    """
    if not isinstance(left, Node) or left.type.name != role:
      return self.combine(role, node, [left, right])
    for child in self.tokens[left._end:right._start]:
      left.append_child(child)
    left.append_child(right)
    left._end = right._end
    return left

  lower_BooleanOperation = lower_BinaryOperation

  def lower_UnaryOperation(self, node):
    return self.combine(
        'not_test' if isinstance(node.operator, cst.Not) else 'factor', node,
        [self.lower(node.expression)])

  def lower_Comparison(self, node):
    parts = [self.lower(node.left)]
    for comparison in node.comparisons:
      op = comparison.operator
      if isinstance(op, (cst.NotIn, cst.IsNot)):
        parts.append(self.combine('comp_op', op))
      parts.append(self.lower(comparison.comparator))
    return self.combine('comparison', node, parts)

  def argument(self, node):
    s, e = self.span(node)
    if isinstance(node.comma, cst.Comma):
      e = self.span(node.comma)[0]
    value = self.lower(node.value)
    # An unparenthesized generator or walrus has an argument context, not an
    # extra context of its own.
    if isinstance(node.value,
                  (cst.GeneratorExp, cst.NamedExpr)) and not node.value.lpar:
      value = self.group('argument', value._start, value._end,
                         value.children if isinstance(value, Node) else [value])
    return self.group('argument', s, e, [self.lower(node.keyword), value])

  def lower_Call(self, node):
    base = self.lower(node.func)
    s, e = self.span(node)
    args = [self.argument(a) for a in node.args]
    part = self.group('arglist', base._end + 1, e - 1, args)
    trailer = self.group('trailer', base._end, e, [part], True)
    return self.extend('power', node, base, trailer)

  def lower_Attribute(self, node):
    base = self.lower(node.value)
    trailer = self.group('trailer', base._end,
                         self.span(node)[1], [self.lower(node.attr)], True)
    return self.extend('power', node, base, trailer)

  def lower_Subscript(self, node):
    base = self.lower(node.value)
    slices = [self.lower(s.slice) for s in node.slice]
    args = self.group('subscriptlist',
                      self.span(node.lbracket)[1],
                      self.span(node.rbracket)[0], slices)
    trailer = self.group('trailer', base._end, self.span(node)[1], [args], True)
    return self.extend('power', node, base, trailer)

  def lower_Index(self, node):
    value = self.lower(node.value)
    if isinstance(node.value, cst.NamedExpr) and not node.value.lpar:
      return self.combine('subscript', node, value.children)
    return self.combine('star_expr', node, [value]) if node.star else value

  def lower_Slice(self, node):
    parts = [self.lower(node.lower), self.lower(node.upper)]
    if isinstance(node.second_colon, cst.Colon):
      parts.append(
          self.group('sliceop',
                     self.span(node.second_colon)[0],
                     self.span(node)[1], [self.lower(node.step)]))
    return self.combine('subscript', node, parts)

  def sequence(self, node, elements, role):
    parts = []
    for element in elements:
      if isinstance(element, cst.StarredElement):
        s, e = self.span(element)
        if isinstance(element.comma, cst.Comma):
          e = self.span(element.comma)[0]
        part = self.group('star_expr', s, e, [self.lower(element.value)])
      else:
        part = self.lower(element.value)
      parts.append(part)
    return self.combine(role, node, parts)

  def container(self, node, role, parts, flatten=()):
    s, e = self.span(node)
    inner = self.group(role, s + 1, e - 1, parts, flatten=flatten)
    return self.group('atom', s, e, [inner], True)

  def lower_List(self, node):
    parts = [self.element(e) for e in node.elements]
    return self.container(node, 'listmaker', parts)

  def element(self, node):
    s, e = self.span(node)
    if isinstance(node.comma, cst.Comma):
      e = self.span(node.comma)[0]
    if isinstance(node, cst.StarredElement):
      return self.group('star_expr', s, e, [self.lower(node.value)])
    return self.lower(node.value)

  lower_StarredElement = element

  def lower_Set(self, node):
    return self.container(
        node,
        'dictsetmaker', [self.element(e) for e in node.elements],
        flatten=('namedexpr_test',))

  def lower_Dict(self, node):
    parts = []
    for element in node.elements:
      if isinstance(element, cst.DictElement):
        parts.extend([self.lower(element.key), self.lower(element.value)])
      else:
        parts.append(self.lower(element.value))
    return self.container(node, 'dictsetmaker', parts)

  def comp_for(self, node):
    suffix = self.comp_for(node.inner_for_in) if node.inner_for_in else None
    for cond in reversed(node.ifs):
      end = suffix._end if suffix else self.span(cond)[1]
      suffix = self.group('comp_if',
                          self.span(cond)[0], end,
                          [self.lower(cond.test), suffix])
    return self.combine(
        'comp_for', node,
        [self.lower(node.target, 'exprlist'),
         self.lower(node.iter), suffix])

  def lower_ListComp(self, node):
    return self.container(
        node, 'listmaker',
        [self.lower(node.elt), self.comp_for(node.for_in)])

  def lower_SetComp(self, node):
    return self.container(
        node, 'dictsetmaker',
        [self.lower(node.elt), self.comp_for(node.for_in)])

  def lower_DictComp(self, node):
    return self.container(node, 'dictsetmaker', [
        self.lower(node.key),
        self.lower(node.value),
        self.comp_for(node.for_in)
    ])

  def lower_StarredDictComp(self, node):
    return self.container(node, 'dictsetmaker',
                          [self.lower(node.value),
                           self.comp_for(node.for_in)])

  def lower_GeneratorExp(self, node):
    return self.combine(
        'testlist_gexp', node,
        [self.lower(node.elt), self.comp_for(node.for_in)])

  def lower_ConcatenatedString(self, node):
    parts = []
    part = node
    while isinstance(part, cst.ConcatenatedString):
      parts.append(self.lower(part.left))
      part = part.right
    parts.append(self.lower(part))
    return self.combine('atom', node, parts)

  def lower_Match(self, node):
    return self.combine('match_stmt', node,
                        [self.lower(node.subject, 'subject_expr')] +
                        [self.lower(case) for case in node.cases])

  def lower_MatchCase(self, node):
    parts = [self.pattern(node.pattern), self.lower(node.body)]
    if node.guard:
      parts.append(
          self.group('guard',
                     self.span(node.guard)[0] - 1,
                     self.span(node.guard)[1], [self.lower(node.guard)]))
    return self.combine('case_block', node, parts)

  def pattern(self, node, kind=Kind.pattern):
    """Lower a pattern whose 'as' has a context other than asexpr_test."""
    result = self.lower(node)
    if isinstance(node, cst.MatchAs) and not node.lpar and isinstance(
        result, Node):
      result.type = kind
    return result

  def lower_MatchAs(self, node):
    return self.combine('asexpr_test', node,
                        [self.lower(node.pattern),
                         self.lower(node.name)])

  def lower_MatchOr(self, node):
    return self.combine('expr', node,
                        [self.lower(e.pattern) for e in node.patterns])

  def lower_MatchStar(self, node):
    start, end = self.span(node)
    if isinstance(node.comma, cst.Comma):
      end = self.span(node.comma)[0]
    return self.group('star_expr', start, end, [self.lower(node.name)])

  def lower_MatchList(self, node):
    if node.lbracket is None:
      return self.combine('patterns', node, [
          self.lower(p)
          if isinstance(p, cst.MatchStar) else self.pattern(p.value)
          for p in node.patterns
      ])
    parts = [
        self.lower(p if isinstance(p, cst.MatchStar) else p.value)
        for p in node.patterns
    ]
    return self.container(node, 'listmaker', parts)

  def lower_MatchTuple(self, node):
    return self.combine('testlist_gexp', node, [
        self.lower(p if isinstance(p, cst.MatchStar) else p.value)
        for p in node.patterns
    ])

  def lower_MatchMapping(self, node):
    parts = []
    for element in node.elements:
      parts.extend([self.lower(element.key), self.lower(element.pattern)])
    if node.rest:
      parts.append(self.lower(node.rest))
    return self.container(node, 'dictsetmaker', parts)

  def lower_MatchClass(self, node):
    base = self.lower(node.cls)
    parts = [
        self.lower(p) if isinstance(p, cst.MatchStar) else self.pattern(
            p.value, Kind.argument) for p in node.patterns
    ]
    for kw in node.kwds:
      s, e = self.span(kw)
      if isinstance(kw.comma, cst.Comma):
        e = self.span(kw.comma)[0]
      parts.append(
          self.group(
              'argument', s, e,
              [self.lower(kw.key), self.lower(kw.pattern)]))
    s, e = self.span(node)
    args = self.group('arglist', base._end + 1, e - 1, parts)
    return self.extend('power', node, base,
                       self.group('trailer', base._end, e, [args], True))
