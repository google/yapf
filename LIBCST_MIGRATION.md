# LibCST migration

## Scope

LibCST replaces the parser that YAPF used to vendor. The formatter retains its
layout search and style options; this is not a rewrite of the style engine.
Every statement and expression that LibCST 1.9.0 to 1.10.0 can represent has a
layout rule. A node type that a later release adds is rejected explicitly by the
layout adapter until it gets one. String interiors stay verbatim.

## Pipeline and ownership

```
source -> libcst.parse_module -> immutable LibCST Module
       -> code-generation emissions + typed-node lowering
       -> mutable YAPF layout groups and formatting tokens
       -> existing annotation passes and line-breaking search -> source
```

`yapf/layout/frontend.py` is the parser-facing boundary. LibCST's code generator
emits the exact spelling of identifiers, literals, comments, whitespace,
keywords, and punctuation. Its fixed punctuation/keyword fragments are split
into layout tokens; arbitrary Python source is never lexed or parsed again.
Required call parentheses and multi-token operators are materialized here.
Literal contents remain opaque. Source positions are character-based, not
byte offsets. Each lowering is checked for exact token identity and order.

Typed LibCST nodes are lowered into semantic layout categories such as call
arguments, arithmetic precedence groups, suites, and parameter lists. These
are not grammar productions: they contain no parsing rules, lookahead,
backtracking, or syntax validation. Unsupported CST nodes fail explicitly.

`tree.py` is a small mutable layout IR: parent/child links, token spelling,
source position, trivia, and formatting annotations. It is not a copy of the
old parser or its pattern matcher. The active comment/continuation,
blank-line, subtype, split-penalty and logical-line passes are retained under
`yapf.layout` because they express existing formatting policy. They operate on
the layout IR, never mutate the LibCST tree, and do not parse Python.

## Removed code

- `third_party/yapf_third_party/_ylib2to3/` in its entirety, including grammars,
  tokenizer, parser generator/driver, pattern matching, and fixers.
- `yapf/pyparser/` and `FormatAST`, the alternate host-AST/tokenize path.
- `yapf/pytree/`, replaced by the parser-independent layout package.
- Legacy parser exceptions, grammar caches, and packaging of grammar files.

The separate `yapf_diff` utility and its license remain in `third_party`.
Standard-library encoding detection still uses `tokenize.detect_encoding`;
that is not a source-parsing fallback.

## Compatibility

`FormatCode` and `FormatFile` retain their signatures and return values. The
CLI, styles, selected-line formatting, disabled regions, diff generation,
encodings and line endings continue to use the existing formatting policy.

`FormatTree` now takes `libcst.Module`; legacy tree objects and ASTs are not
accepted. It never mutates its input and supports constructed modules, even
when immutable node objects are shared between source locations. Parsed
modules normally have unique node identities; only shared-node modules need
a deep clone before lowering. `FormatAST` is removed with no legacy shim.

Parser diagnostics retain filename/line/column but their wording and exact
error position can differ from the previous parser. LibCST rejects some
invalid inputs previously accepted by the permissive Python-2-era grammar.
Three pre-existing fixtures were corrected while preserving their formatting
intent: duplicate bare `except`, a `1000000L` numeric literal, and an
unparenthesized generator followed by a comma. The stdin diagnostic test now
checks the diagnostic location rather than the old parser's wording. No
original test methods were dropped.

The runtime minimum is Python 3.9. LibCST includes a native extension: ensure
wheels exist in the package mirror for each interpreter/platform, or arrange
a Rust source-build toolchain. LibCST publishes wheels for Python 3.9 through
3.15, the versions that YAPF's CI runs.

## Known restrictions

These programs are valid Python, but LibCST rejects them in every supported
release (last checked: 1.10.0). YAPF reports an error and leaves the file alone
rather than retaining an alternate parser or silently changing the source.

- `class C(metaclass=M, *bases): pass`. LibCST stores bases and keyword
  arguments separately. The equivalent `class C(*bases, metaclass=M)` works.
- `(x): int = 1`, with parentheses around an annotated name.
- A comprehension with a line break between `async` and `for`.
- Adjacent template strings, `t"a" t"b"`.
- The `<>` operator after `from __future__ import barry_as_FLUFL`.
- Indentation that reaches the same column with different characters, such as a
  tab in one line and a space and a tab in the next one.
- A line with nothing but a backslash in front of a statement, or a form feed
  between a block's header and its first statement, if a multi-line string in
  the same file has such a line too.

LibCST's native parser is recursive. YAPF runs it on a stack that has room for
many thousand nested nodes, but far more of them still crash the interpreter
instead of raising an exception. Don't format untrusted source in a process that
has to survive it.

## Dependency contract and source preservation

The requirement is `libcst>=1.9.0,<2`.

- 1.9.0 is the oldest release with wheels and syntax support for all Python
  versions that YAPF supports. It installs on each of them, so older releases
  would not make YAPF available to anyone else.
  1.10.0 is preferable if there is a choice: its parser is about ten times as
  fast, and 1.9.0 takes quadratic time for very long chains of operators or
  attributes. Installers pick the newest release anyway.
- There is no cap on the minor version. LibCST releases minor versions much more
  often than YAPF is released, and YAPF is commonly installed next to linters
  and codemods that need LibCST too. A cap would hold them all back, or make
  the installation fail.
- A new release that breaks the adapter causes an error, not a damaged file:
  each file is checked for an exact round trip and for unchanged token identity
  and order before it is formatted.
- The next major version may change the public node classes, so it has to be
  tested first.

The emission adapter deliberately uses one private interface,
`libcst._nodes.internal.CodegenState`, and module code generation hooks. That
keeps all implicit punctuation observable without adding another Python
tokenizer. Both are the same in 1.9.0 and 1.10.0, although 1.10.0 replaced the
native parser. CI runs the test suite with the oldest supported and the newest
release. When LibCST has a new release, also run the differential corpus and
inspect hook changes explicitly.

Every source parse must reproduce the normalized input exactly. LibCST loses
some whitespace, such as the spaces before the colon in `except A :`, a form
feed directly in front of a statement, or a line with nothing but a backslash.
The adapter compares the generated code with the source as it goes, and puts
lost whitespace and backslashes back as trivia, so that positions stay exact.
Any other difference is an error.

A line with nothing but a backslash in front of a statement has no effect except
that its indentation counts instead of the statement's. YAPF turns it into an
empty line. The previous parser kept it, which often gave invalid code.

LibCST (1.9.0 and 1.10.0) can also drop an indented comment at module EOF:

```python
import libcst
source = "x=1\n # one\n # two\n"
assert libcst.parse_module(source).code == source  # Fails.
```

Only after an otherwise successful but lossy parse, YAPF reparses with a final
`pass` sentinel so EOF comments become leading lines. It removes that exact
sentinel, restores its leading lines as the module footer, and again requires
exact source-text equality. This does not introduce a parser, change
invalid source to valid source, or suppress errors. If recovery is not exact,
formatting fails closed. An externally supplied `FormatTree` module cannot
recover text that was already lost before the caller passed it to YAPF.

LibCST nests `elif` clauses, operator chains, method chains and adjacent
strings, which are flat in the layout. The front end therefore runs in a thread
with a large stack. For a file that exceeds the recursion limit, it raises the
limit until it is done. That limit is global to the interpreter: on Python 3.9
and 3.10, an endless recursion in another thread at that very moment would
overflow that thread's stack instead of raising `RecursionError`. Without threads it uses the caller's stack and limit. Python 3.12 and 3.13 have a
fixed limit of their own, at about 5000 nested nodes; exceeding it raises
`RecursionError`.

## Verification entry points

```bash
python -m pip install .
python -m unittest discover -p '*_test.py' yapftests/
python -m pytest -q yapftests/libcst_frontend_test.py
```

The migration tests cover emission and source positions, implicit punctuation,
multi-token operators, shared-node modules, input immutability, comment
recovery/fail-closed behavior, API/error boundaries, absence of obsolete
packages, modern syntax, a layout rule for every LibCST node, and unchanged
selection and disabled-region behavior. Existing formatter tests continue to
exercise layout policy.
