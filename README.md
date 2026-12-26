# py-git

[![CI](https://github.com/tinkerverse-dev/py-git/actions/workflows/ci.yml/badge.svg)](https://github.com/tinkerverse-dev/py-git/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A clean-room implementation of Git core internals in pure Python 3.11 using only the standard library.

The repository exposes Git's content-addressable loose object store, binary DIRC v2 index format, commit/tree DAG traversal, and branch/tag workflow in readable modules that interoperate directly with the system `git` binary and pass `git fsck --full --strict`.

## Architecture

```text
Worktree Files                     .git/ Repository
+---------------------+            +------------------------------------------+
| src/app.py          |  pygit add | objects/xx/yyyy...  (zlib-framed SHA-1)  |
| README.md           | ---------> |   blob   -> raw file bytes               |
+---------------------+            |   tree   -> sorted mode/name/20B entries |
         ^                         |   commit -> tree + parents + metadata    |
         | pygit checkout          |   tag    -> annotated target + tagger    |
         | (dirty-tree guard)      +------------------------------------------+
+---------------------+            | index    -> DIRC v2 header + 10-field    |
| GitIndex (DIRC v2)  | <--------> |             stat entries + 8B pad + SHA1 |
+---------------------+            +------------------------------------------+
                                   | HEAD -> ref: refs/heads/<branch> or SHA1 |
                                   | refs/heads/* , refs/tags/*               |
                                   +------------------------------------------+
```

```text
src/pygit/
|-- object_store.py   # SHA-1 framing, atomic loose writes, digest & zlib integrity checks
|-- objects.py        # Blob, Tree (directory '/' sort key), Commit, and Tag binary codecs
|-- index.py          # DIRC v2/v3 parser, UTF-8 byte-sorted writer, atomic save, SHA-1 trailer
|-- repository.py     # Core workflow, dirty-checkout & path-traversal guards, ls-tree, show-ref
`-- cli.py            # Argument parser, subcommand dispatcher, clean non-zero exit handling
```

## Implemented Commands

- Plumbing: `init`, `hash-object [-w]`, `cat-file [-p|-t|-s]`, `ls-tree [-r]`
- Porcelain: `add`, `commit -m`, `status`, `log [-n]`, `branch`, `checkout [-b] [-f]`, `diff`
- Refs and tags: `tag [-a] [-f] [-m]`, `show-ref`

## Quick Start

Run the full unit, security, and bidirectional `git` interoperability test suite:

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

Use the CLI directly with `PYTHONPATH=src`:

```bash
PYTHONPATH=src python -m pygit.cli init /tmp/demo-repo
cd /tmp/demo-repo
echo "hello world" > notes.txt
PYTHONPATH=/path/to/py-git/src python -m pygit.cli add notes.txt
PYTHONPATH=/path/to/py-git/src python -m pygit.cli commit -m "Initial commit"
PYTHONPATH=/path/to/py-git/src python -m pygit.cli ls-tree -r HEAD
git fsck --full --strict
```

## Design Trade-Offs and Scope

- **Loose objects only**: Every object is stored under `.git/objects/xx/yyyy...` with SHA-1 digest verification on read and atomic temp-file replacement on write. Packfiles (`.pack`/`.idx`) and delta compression are omitted to keep storage logic self-contained.
- **DIRC v2 staging index**: The index implements the 12-byte header, 10-field stat metadata, 8-byte NUL padding, UTF-8 byte ordering, and 20-byte SHA-1 trailer, with read support for v3 extended flags. Merge conflict stages (1-3) and index extensions (`TREE`, `REUC`) are out of scope.
- **Safety invariants**: `add`, `checkout`, `create_branch`, and `create_tag` validate worktree containment, `.git` exclusion, ref-format rules, and uncommitted working-tree protection unless `-f`/`force=True` is passed.
- **Local-only operations**: Network transport protocols (`git-upload-pack`, smart HTTP) and 3-way rebase/merge conflict resolution are intentionally outside scope.

## License

MIT License. See [LICENSE](LICENSE).
