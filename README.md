# py-git

A clean-room implementation of Git core internals written from scratch in pure Python 3.11 using only the standard library.

The goal of this repository is to make Git's content-addressable storage, object serialization, index format, and branch workflow easy to read and verify against the real `git` binary. Every binary format follows Git's documented loose-object framing and DIRC v2 index layout, and the test suite validates direct interoperability with system `git` via `git fsck --full`.

## Architecture

```text
src/pygit/
|-- object_store.py   # SHA-1 hashing, zlib framing, and .git/objects loose storage
|-- objects.py        # Blob, Tree, Commit, and Annotated Tag codecs
|-- index.py          # DIRC v2 binary staging index reader and writer
|-- repository.py     # Core workflow: init, add, commit, status, log, branch, checkout, diff
`-- cli.py            # Argument parser and command dispatcher
```

## Implemented Commands

- Repository plumbing: `init`, `hash-object [-w]`, `cat-file [-p|-t|-s]`, `ls-tree`
- Porcelain workflow: `add`, `commit -m`, `status`, `log`, `branch`, `checkout [-b]`, `diff`
- Tags and diagnostics: `tag [-a]`, `show-ref`

## Quick Start

```bash
python -m unittest discover -s tests -v
```

Run the CLI directly by pointing `PYTHONPATH=src` at a directory:

```bash
PYTHONPATH=src python -m pygit.cli init /tmp/demo-repo
cd /tmp/demo-repo
echo "hello world" > notes.txt
PYTHONPATH=/path/to/py-git/src python -m pygit.cli add notes.txt
PYTHONPATH=/path/to/py-git/src python -m pygit.cli commit -m "Initial commit"
git fsck --full
```

## Scope Boundaries

This codebase intentionally implements loose objects, DIRC v2 index entries (10-field stat cache + path + SHA-1), branches under `.git/refs/heads/`, and lightweight/annotated tags. Packfiles (`.pack`/`.idx`), remote network transports (`git-upload-pack`), and rebase conflict resolution are left out to keep the storage layer concise and transparent.

## License

MIT License. See [LICENSE](LICENSE).
