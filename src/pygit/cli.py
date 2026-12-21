"""Command-line entrypoint for pygit."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from .repository import GitRepository


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pygit", description="Pure-Python Git core CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create an empty Git repository")
    p_init.add_argument("path", nargs="?", default=".")
    p_init.add_argument("-b", "--initial-branch", default="main")

    p_hash = sub.add_parser("hash-object", help="Compute object ID and optionally store it")
    p_hash.add_argument("-w", action="store_true", help="Write object into .git/objects")
    p_hash.add_argument("-t", default="blob", help="Object type (blob)")
    p_hash.add_argument("file")

    p_cat = sub.add_parser("cat-file", help="Inspect stored Git object")
    grp = p_cat.add_mutually_exclusive_group(required=True)
    grp.add_argument("-p", action="store_true")
    grp.add_argument("-t", action="store_true")
    grp.add_argument("-s", action="store_true")
    p_cat.add_argument("object")

    p_ls = sub.add_parser("ls-tree", help="List entries of a tree or commit object")
    p_ls.add_argument("-r", "--recursive", action="store_true", help="Recurse into subtrees")
    p_ls.add_argument("target", nargs="?", default="HEAD")

    p_add = sub.add_parser("add", help="Stage files into .git/index")
    p_add.add_argument("paths", nargs="+")

    p_commit = sub.add_parser("commit", help="Create a new commit from staged index")
    p_commit.add_argument("-m", "--message", required=True)

    sub.add_parser("status", help="Show working tree and index status")

    p_log = sub.add_parser("log", help="Show commit history")
    p_log.add_argument("-n", "--max-count", type=int, default=20)

    p_branch = sub.add_parser("branch", help="List or create branches")
    p_branch.add_argument("name", nargs="?")

    p_checkout = sub.add_parser("checkout", help="Switch branch or restore commit tree")
    p_checkout.add_argument("-b", action="store_true")
    p_checkout.add_argument("-f", "--force", action="store_true")
    p_checkout.add_argument("target")

    p_tag = sub.add_parser("tag", help="List or create lightweight/annotated tags")
    p_tag.add_argument("-a", action="store_true")
    p_tag.add_argument("-f", "--force", action="store_true")
    p_tag.add_argument("-m", "--message", default="")
    p_tag.add_argument("name", nargs="?")

    sub.add_parser("show-ref", help="List references in local repository")
    sub.add_parser("diff", help="Show unified diff between index and worktree")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "init":
            repo = GitRepository.init(Path(args.path), default_branch=args.initial_branch)
            print(f"Initialized empty Git repository in {repo.git_dir}")
            return 0

        repo = GitRepository.discover()
        if args.command == "hash-object":
            print(repo.hash_object(Path(args.file), obj_type=args.t, write=args.w))
        elif args.command == "cat-file":
            mode = "-t" if args.t else ("-s" if args.s else "-p")
            print(repo.cat_file(args.object, mode=mode), end="" if mode == "-p" else "\n")
        elif args.command == "ls-tree":
            for mode_str, kind, sha1, path in repo.ls_tree(args.target, recursive=args.recursive):
                print(f"{mode_str} {kind} {sha1}\t{path}")
        elif args.command == "add":
            repo.add(args.paths)
        elif args.command == "commit":
            oid = repo.commit(args.message)
            print(f"[{repo.active_branch_name()} {oid[:7]}] {args.message}")
        elif args.command == "status":
            st = repo.status()
            print(f"On branch {st.branch}")
            for p in st.staged_new:
                print(f"  new file:   {p}")
            for p in st.staged_modified:
                print(f"  modified:   {p}")
            for p in st.staged_deleted:
                print(f"  deleted:    {p}")
            for p in st.unstaged_modified:
                print(f"  not staged: {p}")
            for p in st.unstaged_deleted:
                print(f"  missing:    {p}")
            for p in st.untracked:
                print(f"  untracked:  {p}")
        elif args.command == "log":
            for oid, c in repo.log(max_count=args.max_count):
                summary = c.message.splitlines()[0] if c.message else ""
                print(f"{oid[:7]} {summary}")
        elif args.command == "branch":
            if args.name:
                repo.create_branch(args.name)
            else:
                for name, is_cur in repo.list_branches():
                    prefix = "* " if is_cur else "  "
                    print(f"{prefix}{name}")
        elif args.command == "checkout":
            repo.checkout(args.target, create_branch=args.b, force=args.force)
        elif args.command == "tag":
            if args.name:
                repo.create_tag(args.name, annotated=args.a, message=args.message, force=args.force)
            else:
                for tag_name in repo.list_tags():
                    print(tag_name)
        elif args.command == "show-ref":
            for sha, ref_name in repo.show_ref():
                print(f"{sha} {ref_name}")
        elif args.command == "diff":
            print(repo.diff_worktree(), end="")
        return 0
    except (FileNotFoundError, FileExistsError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
