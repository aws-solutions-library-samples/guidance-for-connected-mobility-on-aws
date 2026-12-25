#!/usr/bin/env python3
"""Flatten git submodules into a publish staging tree, or verify that it was done.

publish-to-github.sh clones the release with `git clone --no-local`, which leaves
each submodule as an empty directory and keeps a gitlink (mode 160000) in the
index. Publishing that tree would ship an empty directory and, if the gitlink
survived, a pointer to an internal repository. This tool replaces each submodule
with plain files at its pinned commit, so the public mirror carries the code and
the secret scan reads it.

Usage:
  flatten-submodules.py --source <repo> --ref <ref> --dest <dir>
  flatten-submodules.py --source <repo> --ref <ref> --dest <dir> --verify

Flatten, for each gitlink <path> at <sha> in <ref>:
  - reads the submodule's objects from <source>/<path>, which must be an
    initialised submodule checkout holding <sha>. It never fetches;
  - refuses a submodule that itself contains a gitlink;
  - replaces <dest>/<path> with `git archive <sha>` of the submodule;
  - writes <dest>/<path>/VERSION (version, commit, tag);
  - removes <dest>/.gitmodules once every entry in it is flattened.

Verify reads <ref> again, independently of flatten, and checks that each gitlink
path has at least one regular file besides VERSION, that VERSION names the pinned
commit, that <dest>/.gitmodules is gone, that no .gitmodules is left under a
flattened path, and that no .git file or directory is
left anywhere under <dest> except <dest>/.git.

Exit codes: 0 ok; 1 verify found a problem; 2 flatten refused or a tool error.
The last line printed on success is the summary, for example
`Submodules: 1 flattened (shared@0123456789ab)` or `Submodules: 0 flattened`.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tarfile

GITLINK_MODE = "160000"

# Variables that tell git which repository to use. Inherited from a git hook they
# would make every `git -C <dir>` call below read another repository.
_GIT_LOCATION_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
    "GIT_PREFIX",
)


class Refusal(Exception):
    """Flatten cannot proceed safely (exit 2)."""


def _env():
    env = dict(os.environ)
    for name in _GIT_LOCATION_VARS:
        env.pop(name, None)
    return env


def _git(repo, *args, check=True, binary=False):
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, env=_env(), text=not binary,
    )
    if check and proc.returncode != 0:
        err = proc.stderr if not binary else proc.stderr.decode(errors="replace")
        raise Refusal(f"git {' '.join(args)} failed in {repo}: {err.strip()}")
    return proc


def list_gitlinks(repo, ref):
    """Return [(path, sha)] for every gitlink in the tree of <ref>."""
    out = _git(repo, "ls-tree", "-r", "-z", ref, binary=True).stdout
    links = []
    for entry in out.split(b"\0"):
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        mode, _type, sha = meta.decode().split(" ")
        if mode == GITLINK_MODE:
            links.append((path.decode(), sha))
    return links


def gitmodules_paths(repo, ref):
    """Return the set of submodule paths named in <ref>:.gitmodules, or None if absent."""
    blob = f"{ref}:.gitmodules"
    if _git(repo, "cat-file", "-e", blob, check=False).returncode != 0:
        return None
    proc = _git(repo, "config", "--blob", blob, "-z", "--get-regexp",
                r"^submodule\..*\.path$", check=False)
    if proc.returncode not in (0, 1):  # 1 = no matching keys
        raise Refusal(f"cannot parse .gitmodules at {ref}: {proc.stderr.strip()}")
    paths = set()
    for item in proc.stdout.split("\0"):
        if item:
            _key, _, value = item.partition("\n")
            paths.add(value)
    return paths


def _inside(base, path):
    base_real = os.path.realpath(base)
    real = os.path.realpath(path)
    return real == base_real or real.startswith(base_real + os.sep)


def _submodule_repo(source, path, sha):
    """Return the submodule checkout dir after checking it really holds <sha>."""
    sub = os.path.join(source, path)
    missing = (f"submodule {path} at {sha} is not available in {source}: "
               "run git submodule update --init")
    # An uninitialised submodule is an empty directory, and `git -C` on it would
    # silently find the superproject instead. Require the checkout to be its own
    # repository top level.
    if not os.path.isdir(sub) or not os.path.exists(os.path.join(sub, ".git")):
        raise Refusal(missing)
    top = _git(sub, "rev-parse", "--show-toplevel", check=False)
    if top.returncode != 0 or os.path.realpath(top.stdout.strip()) != os.path.realpath(sub):
        raise Refusal(missing)
    if _git(sub, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
        raise Refusal(missing)
    return sub


def _version_text(sub, sha):
    shown = _git(sub, "show", f"{sha}:VERSION", check=False)
    version = "none"
    if shown.returncode == 0:
        lines = shown.stdout.splitlines()
        if lines and lines[0].strip():
            version = lines[0].strip()
    described = _git(sub, "describe", "--tags", "--exact-match", sha, check=False)
    tag = described.stdout.strip() if described.returncode == 0 and described.stdout.strip() else "none"
    return f"version: {version}\ncommit: {sha}\ntag: {tag}\n"


def _extract_archive(sub, sha, target):
    proc = subprocess.Popen(
        ["git", "-C", sub, "archive", "--format=tar", sha],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_env(),
    )
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(target, filter="data")
            else:  # Python without extraction filters: check member paths by hand.
                for member in tar:
                    dest = os.path.join(target, member.name)
                    if os.path.isabs(member.name) or not _inside(target, dest):
                        raise Refusal(f"archive member escapes {target}: {member.name}")
                    if member.issym() or member.islnk():
                        link = os.path.join(os.path.dirname(dest), member.linkname)
                        if os.path.isabs(member.linkname) or not _inside(target, link):
                            raise Refusal(f"archive link escapes {target}: {member.name}")
                    tar.extract(member, target)
    except tarfile.TarError as exc:
        raise Refusal(f"cannot extract archive of {sha} into {target}: {exc}")
    finally:
        proc.stdout.close()
        stderr = proc.stderr.read().decode(errors="replace")
        proc.stderr.close()
        rc = proc.wait()
    if rc != 0:
        raise Refusal(f"git archive {sha} failed in {sub}: {stderr.strip()}")


def _summary(links):
    if not links:
        return "Submodules: 0 flattened"
    items = " ".join(f"{p}@{s[:12]}" for p, s in links)
    return f"Submodules: {len(links)} flattened ({items})"


def flatten(source, ref, dest):
    links = list_gitlinks(source, ref)
    if not links:
        print("no submodules")
        if gitmodules_paths(source, ref):
            print(f"warning: {ref}:.gitmodules names submodules but the tree has no gitlinks",
                  file=sys.stderr)
        print(_summary(links))
        return 0

    # Check everything before changing anything in <dest>.
    named = gitmodules_paths(source, ref) or set()
    link_paths = {p for p, _ in links}
    if named != link_paths:
        only_named = sorted(named - link_paths)
        only_linked = sorted(link_paths - named)
        raise Refusal(
            ".gitmodules and the gitlinks at "
            f"{ref} disagree: in .gitmodules only: {only_named or 'none'}; "
            f"gitlink only: {only_linked or 'none'}"
        )

    plan = []
    for path, sha in links:
        target = os.path.join(dest, path)
        if os.path.isabs(path) or not _inside(dest, target) or os.path.realpath(target) == os.path.realpath(dest):
            raise Refusal(f"submodule path {path!r} is outside {dest}")
        sub = _submodule_repo(source, path, sha)
        nested = list_gitlinks(sub, sha)
        if nested:
            raise Refusal(
                f"submodule {path} at {sha} contains nested submodule(s) "
                f"{', '.join(p for p, _ in nested)}: nested submodules are not supported"
            )
        plan.append((path, sha, sub, target))

    for path, sha, sub, target in plan:
        if os.path.islink(target) or os.path.isfile(target):
            os.unlink(target)
        elif os.path.isdir(target):
            shutil.rmtree(target)
        os.makedirs(target)
        _extract_archive(sub, sha, target)
        with open(os.path.join(target, "VERSION"), "w") as fh:
            fh.write(_version_text(sub, sha))
        print(f"flattened {path} at {sha}")

    gitmodules_path = os.path.join(dest, ".gitmodules")
    if os.path.lexists(gitmodules_path):
        os.unlink(gitmodules_path)
    print(_summary(links))
    return 0


def verify(source, ref, dest):
    links = list_gitlinks(source, ref)
    if not links:
        print("no submodules")
        print(_summary(links))
        return 0

    problems = []
    for path, sha in links:
        target = os.path.join(dest, path)
        if not os.path.isdir(target) or os.path.islink(target):
            problems.append(f"{path}: missing from {dest}")
            continue
        has_file = False
        for dirpath, dirnames, filenames in os.walk(target):
            for name in dirnames + filenames:
                if name == ".gitmodules":
                    rel = os.path.relpath(os.path.join(dirpath, name), dest)
                    problems.append(f"{rel}: .gitmodules inside a flattened submodule")
        for dirpath, dirnames, filenames in os.walk(target):
            for name in filenames:
                full = os.path.join(dirpath, name)
                if os.path.relpath(full, target) == "VERSION":
                    continue
                if os.path.isfile(full) and not os.path.islink(full):
                    has_file = True
                    break
            if has_file:
                break
        if not has_file:
            problems.append(f"{path}: no files besides VERSION (submodule not flattened)")
        version_file = os.path.join(target, "VERSION")
        try:
            with open(version_file) as fh:
                lines = fh.read().splitlines()
        except OSError:
            lines = []
        if f"commit: {sha}" not in lines:
            problems.append(f"{path}/VERSION: does not say commit: {sha}")

    if os.path.lexists(os.path.join(dest, ".gitmodules")):
        problems.append(".gitmodules: still present")

    top_git = os.path.join(dest, ".git")
    for dirpath, dirnames, filenames in os.walk(dest):
        if dirpath == dest and ".git" in dirnames:
            dirnames.remove(".git")
        for name in list(dirnames) + filenames:
            full = os.path.join(dirpath, name)
            if name == ".git" and full != top_git:
                problems.append(f"{os.path.relpath(full, dest)}: .git left in staging tree")
        if ".git" in dirnames:
            dirnames.remove(".git")

    if problems:
        for p in problems:
            print(f"verify: {p}", file=sys.stderr)
        return 1
    print(_summary(links))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", required=True, help="source repository (with initialised submodules)")
    parser.add_argument("--ref", required=True, help="tag or commit being published")
    parser.add_argument("--dest", required=True, help="staging tree checked out at --ref")
    parser.add_argument("--verify", action="store_true", help="check a flattened tree, change nothing")
    args = parser.parse_args(argv)

    source = os.path.abspath(args.source)
    dest = os.path.abspath(args.dest)
    if not os.path.isdir(dest):
        print(f"error: dest is not a directory: {dest}", file=sys.stderr)
        return 2
    try:
        if args.verify:
            return verify(source, args.ref, dest)
        return flatten(source, args.ref, dest)
    except Refusal as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
