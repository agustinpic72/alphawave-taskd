from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import zlib


def configured_terms() -> list[tuple[bytes, bool]]:
    source = Path(os.environ["PUBLICATION_AUDIT_PRIVATE_TERMS_FILE"])
    terms: list[tuple[bytes, bool]] = []
    for raw_line in source.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        is_alias = line.startswith("alias:")
        value = line.removeprefix("alias:").strip()
        if value:
            terms.append((value.encode("utf-8"), is_alias))
    return terms


def encoded_variants(term: bytes) -> dict[str, bytes]:
    escaped = b"".join(f"\\x{byte:02x}".encode("ascii") for byte in term)
    percent = b"".join(f"%{byte:02X}".encode("ascii") for byte in term)
    encoded = base64.b64encode(term)
    return {
        "literal": term,
        "hex": term.hex().encode("ascii"),
        "base64": encoded,
        "base64-unpadded": encoded.rstrip(b"="),
        "escaped-byte": escaped,
        "percent-encoded": percent,
    }


def decompressed_payloads(data: bytes) -> list[tuple[str, bytes]]:
    payloads: list[tuple[str, bytes]] = []
    for label, decoder in (("gzip", gzip.decompress), ("zlib", zlib.decompress)):
        try:
            payloads.append((label, decoder(data)))
        except (OSError, EOFError, zlib.error):
            continue
    return payloads


def remove_lockfile_integrity_values(path: Path, data: bytes) -> bytes:
    if path.name != "package-lock.json":
        return data
    try:
        document = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return data

    def sanitize(value: object) -> object:
        if isinstance(value, dict):
            return {key: sanitize(item) for key, item in value.items() if key != "integrity"}
        if isinstance(value, list):
            return [sanitize(item) for item in value]
        return value

    return json.dumps(sanitize(document), sort_keys=True).encode("utf-8")

def contains_variant(payload: bytes, variant: bytes, *, is_alias: bool, case_sensitive: bool) -> bool:
    haystack = payload if case_sensitive else payload.lower()
    needle = variant if case_sensitive else variant.lower()
    start = 0
    while True:
        index = haystack.find(needle, start)
        if index < 0:
            return False
        if not is_alias:
            return True
        before = haystack[index - 1] if index > 0 else None
        after_index = index + len(needle)
        after = haystack[after_index] if after_index < len(haystack) else None
        before_is_token = before is not None and (chr(before).isalnum() or before == ord("_"))
        after_is_token = after is not None and (chr(after).isalnum() or after == ord("_"))
        if not before_is_token and not after_is_token:
            return True
        start = index + 1



class ScanInputError(ValueError):
    pass


def git(*args: str) -> bytes:
    return subprocess.run(
        ["git", "--no-replace-objects", *args],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ).stdout


class TaxonomyScan:
    def __init__(self) -> None:
        terms = configured_terms()
        if not terms:
            raise ScanInputError("Private taxonomy configuration is empty.")
        self.variants = [
            (encoding, variant, is_alias)
            for term, is_alias in terms
            for encoding, variant in encoded_variants(term).items()
        ]
        self.matches: set[str] = set()

    def scan(self, label: str, data: bytes) -> None:
        try:
            data.decode("utf-8")
            is_text = True
        except UnicodeDecodeError:
            is_text = False
        for encoding, variant, is_alias in self.variants:
            match_type = f"{label}/{encoding}"
            if match_type in self.matches or (is_alias and not is_text):
                continue
            if contains_variant(
                data, variant, is_alias=is_alias, case_sensitive=encoding.startswith("base64"),
            ):
                self.matches.add(match_type)

    def scan_file(self, path: Path, data: bytes) -> None:
        data = remove_lockfile_integrity_values(path, data)
        self.scan("raw", data)
        for label, payload in decompressed_payloads(data):
            self.scan(label, payload)

    def working_tree(self) -> None:
        for name in git("ls-files", "-z").split(b"\0"):
            if not name:
                continue
            self.scan("path", name)
            path = Path(os.fsdecode(name))
            if path.is_symlink():
                self.scan_file(path, os.fsencode(os.readlink(path)))
            elif path.is_file():
                self.scan_file(path, path.read_bytes())

    def history(self, revisions: list[str]) -> None:
        if not revisions:
            return
        if git("rev-parse", "--is-shallow-repository").strip() == b"true":
            raise ScanInputError("A full Git history is required for the publication scan.")

        commits: set[bytes] = set()
        trees: set[bytes] = set()
        files: set[tuple[bytes, bool]] = set()
        paths: set[bytes] = set()
        tags: set[bytes] = set()
        roots: list[bytes] = []
        with GitObjects() as objects:
            for revision in revisions:
                oid = git("rev-parse", "--verify", "--end-of-options", revision).strip()
                kind, data = objects.read(oid)
                while kind == b"tag":
                    if oid not in tags:
                        self.scan("tag", data.partition(b"\n\n")[2])
                        tags.add(oid)
                    oid = data.splitlines()[0].removeprefix(b"object ")
                    kind, data = objects.read(oid)
                if kind != b"commit":
                    raise ScanInputError("Publication history requires a commit or a tag pointing to a commit.")
                roots.append(oid)

            while roots:
                oid = roots.pop()
                if oid in commits:
                    continue
                commits.add(oid)
                _, data = objects.read(oid)
                headers, _, message = data.partition(b"\n\n")
                self.scan("commit", message)
                header_lines = headers.splitlines()
                roots.extend(line.removeprefix(b"parent ") for line in header_lines if line.startswith(b"parent "))
                tree = header_lines[0].removeprefix(b"tree ")
                if tree in trees:
                    continue
                trees.add(tree)
                for entry in git("ls-tree", "-r", "-t", "-z", tree.decode("ascii")).split(b"\0"):
                    if not entry:
                        continue
                    attributes, name = entry.split(b"\t", 1)
                    _, kind, file_oid = attributes.split()
                    if name not in paths:
                        paths.add(name)
                        self.scan("path", name)
                    if kind != b"blob":
                        continue
                    path = Path(os.fsdecode(name))
                    file_key = (file_oid, path.name == "package-lock.json")
                    if file_key in files:
                        continue
                    files.add(file_key)
                    _, content = objects.read(file_oid)
                    self.scan_file(path, content)


class GitObjects:
    def __enter__(self) -> "GitObjects":
        self.process = subprocess.Popen(
            ["git", "--no-replace-objects", "cat-file", "--batch"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        return self

    def read(self, oid: bytes) -> tuple[bytes, bytes]:
        if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", oid):
            raise ScanInputError("Publication scan received an invalid Git object ID.")
        request, response = self.process.stdin, self.process.stdout
        assert request is not None and response is not None
        request.write(oid + b"\n")
        request.flush()
        header = response.readline().split()
        if len(header) != 3 or header[0] != oid:
            raise ScanInputError("Publication scan could not read a Git object.")
        _, kind, size = header
        content = response.read(int(size))
        if len(content) != int(size) or response.read(1) != b"\n":
            raise ScanInputError("Publication scan could not read a complete Git object.")
        return kind, content

    def __exit__(self, *_: object) -> None:
        assert self.process.stdin is not None and self.process.stdout is not None
        self.process.stdin.close()
        self.process.stdout.close()
        self.process.wait()


def pushed_revisions(scan: TaxonomyScan) -> list[str]:
    revisions = []
    for line in sys.stdin.buffer:
        fields = line.split()
        if len(fields) != 4:
            raise ScanInputError("Publication scan received an invalid pre-push ref update.")
        _, local_oid, remote_ref, _ = fields
        if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", local_oid):
            raise ScanInputError("Publication scan received an invalid pre-push object ID.")
        if local_oid.strip(b"0"):
            scan.scan("ref", remote_ref)
            revisions.append(local_oid.decode("ascii"))
    return revisions


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan publication content for configured private taxonomy.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--history", nargs="+", metavar="REVISION")
    mode.add_argument("--pre-push", action="store_true")
    args = parser.parse_args()
    try:
        scan = TaxonomyScan()
        if args.pre_push:
            scan.history(pushed_revisions(scan))
        elif args.history:
            scan.history(args.history)
        else:
            scan.working_tree()
    except ScanInputError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (ValueError, OSError, KeyError, IndexError, subprocess.SubprocessError):
        print("Publication taxonomy scan could not read its inputs.", file=sys.stderr)
        return 2

    if scan.matches:
        for match_type in sorted(scan.matches):
            print(f"Forbidden taxonomy detected ({match_type}); values and paths withheld.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
