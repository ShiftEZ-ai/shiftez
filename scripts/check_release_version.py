"""Check that a release tag matches the app version stored in its target commit."""
import argparse
import ast
import re
import subprocess


NUMBER = r"(?:0|[1-9][0-9]*)"
APP_VERSION = re.compile(rf"{NUMBER}\.{NUMBER}\.{NUMBER}")
CANDIDATE_TAG = re.compile(rf"v(?P<version>{NUMBER}\.{NUMBER}\.{NUMBER})-rc\.{NUMBER}")
RELEASE_TAG = re.compile(rf"v(?P<version>{NUMBER}\.{NUMBER}\.{NUMBER})(?:-rc\.{NUMBER})?")
COMMIT = re.compile(r"[0-9a-f]{40}")


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], stderr=subprocess.PIPE)


def verify_annotated_tag(tag, commit):
    """Verify that refs/tags/<tag> exists as an immutable annotated tag pointing directly to commit."""
    if not isinstance(tag, str) or RELEASE_TAG.fullmatch(tag) is None:
        raise ValueError("expected a tag of the form vX.Y.Z or vX.Y.Z-rc.N")
    if not isinstance(commit, str) or COMMIT.fullmatch(commit) is None:
        raise ValueError("expected a full commit SHA")
    tag_ref = f"refs/tags/{tag}"
    try:
        tag_sha = git("show-ref", "--verify", "--hash", "--", tag_ref).decode().strip()
    except (OSError, subprocess.CalledProcessError):
        raise ValueError(f"tag {tag} does not exist at {tag_ref}") from None
    if not COMMIT.fullmatch(tag_sha):
        raise ValueError(f"tag {tag} does not resolve to a full git object SHA")
    try:
        object_type = git("cat-file", "-t", "--", tag_sha).decode().strip()
    except (OSError, subprocess.CalledProcessError):
        raise ValueError(f"could not inspect git object for {tag_ref}") from None
    if object_type != "tag":
        raise ValueError(f"tag {tag} must be an annotated tag in {tag_ref}")
    try:
        raw_tag = git("cat-file", "tag", tag_sha)
    except (OSError, subprocess.CalledProcessError):
        raise ValueError(f"could not read annotated tag object for {tag_ref}") from None
    header_block, _, _ = raw_tag.partition(b"\n\n")
    fields = {}
    for line in header_block.splitlines():
        if line.startswith(b" "):
            continue
        key, sep, value = line.partition(b" ")
        if not sep or key not in (b"object", b"type", b"tag"):
            continue
        name = key.decode("ascii")
        if name in fields:
            raise ValueError(f"annotated tag {tag} has a duplicate {name} header")
        try:
            fields[name] = value.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"annotated tag {tag} has a non-UTF-8 {name} header") from None
    if (fields.get("tag"), fields.get("type"), fields.get("object")) != (tag, "commit", commit):
        raise ValueError(f"annotated tag {tag} must point directly to commit {commit}")
    return tag_sha


def main():
    # Every successful invocation must check a tag and commit.
    parser = argparse.ArgumentParser(description=__doc__, add_help=False, allow_abbrev=False)
    parser.add_argument("--require-tag", action="store_true")
    parser.add_argument("tag")
    parser.add_argument("commit")
    args = parser.parse_args()
    tag = RELEASE_TAG.fullmatch(args.tag)
    if tag is None:
        parser.error("expected a tag of the form vX.Y.Z or vX.Y.Z-rc.N")

    try:
        commit = git("rev-parse", "--verify", "--end-of-options", args.commit + "^{commit}").decode().strip()
        source = ast.parse(git("show", f"{commit}:apps/api/version.py"))
        versions = []
        for statement in source.body:
            match statement:
                case ast.Assign(targets=[ast.Name(id="__version__")], value=ast.Constant(value=str() as value)):
                    versions.append(value)
        [version] = versions
    except (OSError, subprocess.CalledProcessError, SyntaxError, ValueError):
        parser.error("could not read a single literal app version from the target commit")

    expected = tag["version"]
    if version != expected:
        parser.error(f"tag {args.tag} requires version {expected}, but commit {commit} reports {version!r}")

    if args.require_tag:
        try:
            verify_annotated_tag(args.tag, commit)
        except ValueError as error:
            parser.error(str(error))


if __name__ == "__main__":
    main()
