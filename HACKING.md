## Running YAPF on itself

- To run YAPF on all of YAPF:

```bash
$ pipx run --spec=${PWD} --no-cache yapf -m -i -r yapf/ yapftests/ third_party/
```

- To run YAPF on just the files changed in the current git branch:

```bash
$ pipx run --spec=${PWD} --no-cache yapf -m -i $(git diff --name-only @{upstream})
```

## Testing and building redistributables locally

YAPF uses tox 3 to test against multiple python versions and to build redistributables.

Tox will opportunistically use pyenv environments when available.
To configure pyenv run the following in bash:

```bash
$ xargs -t -n1 pyenv install  < .python-version
```

Test against all supported Python versions that are currently installed:
```bash
$ pipx run --spec='tox<4' tox
```

Build and test the sdist and wheel against your default Python environment. The redistributables will be in the `dist` directory.
```bash
$ pipx run --spec='tox<4' tox -e bdist_wheel -e sdist
```

## Releasing a new version

1. Install all expected pyenv environements
    ```bash
    $ xargs -t -n1 pyenv install  < .python-version
    ```

1. Run tests against Python 3.9 - 3.15 with
    ```bash
    $ pipx run --spec='tox<4' tox
    ```

1. Bump version in `yapf/_version.py`.

1. Build and test redistributables

    ```bash
    $ pipx run --spec='tox<4' tox -e bdist_wheel -e sdist
    ```

1. Check that it looks OK.
   1. Install it onto a virtualenv,
   1. run tests, and
   1. run yapf as a tool.

1. Push to PyPI:

    ```bash
    $ pipx run twine upload dist/*
    ```

1. Test in a clean virtualenv that 'pip install yapf' works with the new
  version.

1. Commit the version bump and add tag with:

    ```bash
    $ git tag v$(VERSION_NUM)
    $ git push --tags
    ```

## Parser and layout changes

`libcst.parse_module` is the only Python parser. `yapf/layout/frontend.py` runs
LibCST's code generator, splits what it emits into tokens, and groups them by
the LibCST nodes they belong to. The result is the mutable tree in
`yapf/layout/tree.py`, which the other passes in `yapf/layout` annotate. It never
lexes or parses source, and it never changes the LibCST module.

- **Exact source:** the front end compares the generated code with the source. It
  puts back whitespace that LibCST loses, such as the spaces before the colon in
  `except A :`, and recovers indented comments at the end of the file with a
  second parse. Any other difference is an error, so a file is never damaged.
- **New nodes:** a LibCST node without a `Lower_` method is rejected.
  `libcst_frontend_test.py` fails if the installed LibCST has such a node.
- **Deep nesting:** LibCST nests `elif` clauses and operator, method and string
  chains. The front end therefore runs in a thread with a large stack, and raises
  the global recursion limit while it handles a file that needs it. On Python 3.9
  and 3.10, an endless recursion in another thread at that moment overflows its
  stack instead of raising `RecursionError`. Python 3.12 and 3.13 raise
  `RecursionError` above about 5000 nested nodes, or 1500 on Windows.

### LibCST versions

YAPF needs `libcst>=1.9.0,<2`. 1.9.0 is the first release with wheels and syntax
for every Python version that YAPF supports. 1.10.0 is about ten times as fast.
There is no cap on the minor version: LibCST is released more often than YAPF, and
a cap would hold back other packages in the same environment. A release that
breaks the front end causes errors, not damaged files.

The front end uses one private interface, `libcst._nodes.internal.CodegenState`.
CI runs the tests with the oldest and the newest release. For a new release, also
compare the output on a large body of code with that of the previous one.
