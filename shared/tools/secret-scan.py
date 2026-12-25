#!/usr/bin/env python3
"""Secret scanner: walks a directory tree and reports forbidden patterns/strings."""
import argparse
import fnmatch
import hashlib
import json
import os
import re
import sys

try:
    import yaml
except ImportError:
    # Exit 2 (tool error), not 1 (finding): publish-to-github.sh tells the two apart.
    print("error: PyYAML is required (pip install pyyaml)", file=sys.stderr)
    sys.exit(2)

MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 MB
BINARY_CHECK_BYTES = 8192

# Tokenizer for digest-based matching.  We extract candidate tokens and
# sha256-hash each one to compare against the digest set.  This means digest
# canaries only catch secrets that appear as a contiguous token of >=16
# characters in the set [A-Za-z0-9+/=_-] — a real tradeoff versus plaintext
# substring matching.  The reason plaintext `forbidden_strings` entries remain
# the right choice for short, low-entropy codenames (e.g. a 3-char customer
# abbreviation, deliberately not named here) is exactly
# this: such strings often contain characters outside this charset, and even if
# they don't, a 3-8 char token produces too many false positive sha256 collisions
# with other tokens to be useful.
_DIGEST_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_-]{16,}")

# Shape validation for `forbidden_digests` config entries.
_DIGEST_ENTRY_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

# Shape validation for the `sha256` field of a `pinned_files` entry.
# Bare 64-lowercase-hex (no "sha256:" prefix); the prefix is reserved for
# `forbidden_digests` entries so the two shapes are visibly distinct in configs.
_PINNED_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def _sha256_of_file(path):
    """Return the lowercase hex sha256 of a file's content, or None on OSError.

    Used for `pinned_files` matching.  Read in 64 KiB chunks so very large
    inputs (upstream catalogs in the MB range) do not pin memory.
    """
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def load_config(config_path):
    try:
        with open(config_path) as f:
            cfg = yaml.safe_load(f)
    except FileNotFoundError:
        print(f"error: config file not found: {config_path}", file=sys.stderr)
        sys.exit(2)
    except yaml.YAMLError as e:
        print(f"error: invalid YAML config: {e}", file=sys.stderr)
        sys.exit(2)
    for key in ("forbidden_patterns", "forbidden_strings", "scan_exclude"):
        if key not in cfg:
            print(f"error: config missing key: {key}", file=sys.stderr)
            sys.exit(2)
    # Compile regexes eagerly with re.IGNORECASE by default. Pattern canaries
    # (brand: `\bACME\b`, `\bGLOBEX\b`; hostname: `internal\.example\.dev`) and
    # key-prefix patterns (`AKIA`, `ASIA`) are conventionally written without
    # case discipline in source comments and identifiers; a case-sensitive scanner
    # gives a false sense of security on the ergonomic-most-likely casings
    # (`Acme`, `ACME`, `Globex`, `Internal.Example.Dev`). Defense-in-depth at the
    # scanner layer eliminates the need for every future canary author to
    # remember a `(?i)` prefix. Patterns that need case-sensitive matching
    # can opt out per-pattern with the inline `(?-i:...)` flag.
    compiled = {}
    for name, entry in cfg["forbidden_patterns"].items():
        try:
            compiled[name] = (
                re.compile(entry["regex"], re.IGNORECASE),
                entry.get("severity", "critical"),
            )
        except re.error as e:
            print(f"error: invalid regex for pattern '{name}': {e}", file=sys.stderr)
            sys.exit(2)

    # `forbidden_digests` is OPTIONAL — ADP and CVX configs will not have it.
    # Only validate shape when the key is present.
    raw_digests = cfg.get("forbidden_digests")
    if raw_digests is not None:
        if not isinstance(raw_digests, list):
            print(
                "error: forbidden_digests must be a list of sha256:<hex> strings",
                file=sys.stderr,
            )
            sys.exit(2)
        for entry in raw_digests:
            if not isinstance(entry, str) or not _DIGEST_ENTRY_RE.match(entry):
                print(
                    f"error: malformed forbidden_digests entry: {entry!r} — "
                    "must be 'sha256:<64 lowercase hex chars>'",
                    file=sys.stderr,
                )
                sys.exit(2)

    # `pinned_files` is OPTIONAL — a list of `{path, sha256, reason}` entries.
    #
    # A pinned file is skipped by the scanner **only while** its SHA-256 equals
    # the pinned digest.  Any edit — even a one-byte change — reverts the file
    # to normal scanning AND emits a critical `pinned_file_hash_mismatch` finding
    # that names the path, the expected digest, and the digest actually found,
    # so the scanner itself enforces "skipped ⇒ byte-equal to the upstream copy".
    #
    # This is DIFFERENT from `scan_exclude`, which skips a file unconditionally
    # regardless of its content.  Any file eligible for scanner silence because
    # the operator trusts a specific upstream copy (a vendored third-party CSV,
    # a static reference catalog) belongs here, not in `scan_exclude`.
    # Paths are repo-relative to --root and matched exactly (no globbing); each
    # path appears at most once.
    raw_pinned = cfg.get("pinned_files")
    if raw_pinned is not None:
        if not isinstance(raw_pinned, list):
            print(
                "error: pinned_files must be a list of {path, sha256, reason} entries",
                file=sys.stderr,
            )
            sys.exit(2)
        seen_paths = set()
        for entry in raw_pinned:
            if not isinstance(entry, dict):
                print(
                    f"error: malformed pinned_files entry: {entry!r} — "
                    "must be a mapping with keys {path, sha256, reason}",
                    file=sys.stderr,
                )
                sys.exit(2)
            missing = {"path", "sha256", "reason"} - set(entry.keys())
            if missing:
                print(
                    f"error: pinned_files entry missing required key(s) "
                    f"{sorted(missing)}: {entry!r}",
                    file=sys.stderr,
                )
                sys.exit(2)
            path_val = entry["path"]
            sha_val = entry["sha256"]
            reason_val = entry["reason"]
            if not isinstance(path_val, str) or not path_val:
                print(
                    f"error: pinned_files entry has non-string or empty path: {entry!r}",
                    file=sys.stderr,
                )
                sys.exit(2)
            if not isinstance(sha_val, str) or not _PINNED_SHA_RE.match(sha_val):
                print(
                    f"error: pinned_files entry has malformed sha256 {sha_val!r} — "
                    "must be 64 lowercase hex chars",
                    file=sys.stderr,
                )
                sys.exit(2)
            if not isinstance(reason_val, str) or not reason_val.strip():
                print(
                    f"error: pinned_files entry has empty reason: {entry!r} — "
                    "reason is required so audits are self-documenting",
                    file=sys.stderr,
                )
                sys.exit(2)
            # Normalize path separators for cross-platform comparison.
            norm = path_val.replace("\\", "/")
            if norm in seen_paths:
                print(
                    f"error: pinned_files entry duplicates path {norm!r}",
                    file=sys.stderr,
                )
                sys.exit(2)
            seen_paths.add(norm)

    return cfg, compiled


def _glob_to_regex(pat):
    """Convert a gitignore-style glob (with **) to a compiled regex."""
    pat = pat.replace("\\", "/")
    result = ""
    i = 0
    while i < len(pat):
        if pat[i:i+3] == "**/":
            result += "(.*/)?"; i += 3
        elif pat[i:i+2] == "**":
            result += ".*"; i += 2
        elif pat[i] == "*":
            result += "[^/]*"; i += 1
        elif pat[i] == "?":
            result += "[^/]"; i += 1
        else:
            result += re.escape(pat[i]); i += 1
    return re.compile("^" + result + "$")


def matches_exclude(rel_path, exclude_patterns):
    """Return True if rel_path matches any exclude glob (supports ** for any depth)."""
    norm = rel_path.replace("\\", "/")
    for pat in exclude_patterns:
        if _glob_to_regex(pat).match(norm):
            return True
    return False


def is_binary(path):
    try:
        with open(path, "rb") as f:
            chunk = f.read(BINARY_CHECK_BYTES)
        return b"\x00" in chunk
    except OSError:
        return True


def _redact_token(token):
    """Return a redacted representation of a matched token.

    Emits the first 4 and last 4 characters with '...' in between.
    Example: 'SYNTHtestTokenABCD' → 'SYNT...ABCD'.

    This is the one finding type whose `matched` field is deliberately redacted.
    Digest canaries exist precisely so that live credential literals do NOT appear
    in any config, log, or CI output — pasting the full matched token into the
    finding would defeat that purpose.  Four-char prefix + suffix gives an
    operator enough context to locate the offending token in the file (the line
    number is also in the finding) without exposing the full secret.
    """
    if len(token) <= 8:
        # Very short tokens: emit first half and last half
        mid = len(token) // 2
        return f"{token[:mid]}...{token[mid:]}"
    return f"{token[:4]}...{token[-4:]}"


def scan_file(path, rel_path, compiled_patterns, forbidden_strings, forbidden_digest_set=None):
    findings = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                for name, (pattern, severity) in compiled_patterns.items():
                    m = pattern.search(line)
                    if m:
                        findings.append({
                            "file": rel_path,
                            "line": lineno,
                            "pattern_name": name,
                            "matched": m.group(0),
                            "severity": severity,
                        })
                for fs in forbidden_strings:
                    if isinstance(fs, str) and fs in line:
                        findings.append({
                            "file": rel_path,
                            "line": lineno,
                            "pattern_name": f"forbidden_string:{fs}",
                            "matched": fs,
                            "severity": "critical",
                        })
                # Digest-based matching.
                #
                # Tokens are hashed exactly as found — credentials are case-sensitive.
                # This deliberately differs from the re.IGNORECASE default applied to
                # `forbidden_patterns`.  A case-insensitive digest check would require
                # pre-normalising the token, but that would silently miss a credential
                # whose sha256 was registered in its canonical casing.  Operators who
                # register a digest must register the hash of the credential in its
                # exact on-disk form.
                if forbidden_digest_set:
                    for token in _DIGEST_TOKEN_RE.findall(line):
                        token_hash = "sha256:" + hashlib.sha256(token.encode()).hexdigest()
                        if token_hash in forbidden_digest_set:
                            hex_part = token_hash[7:]  # strip "sha256:"
                            findings.append({
                                "file": rel_path,
                                "line": lineno,
                                "pattern_name": f"forbidden_digest:sha256:{hex_part[:8]}...",
                                "matched": _redact_token(token),
                                "severity": "critical",
                            })
    except OSError:
        pass
    return findings


def parse_allow(allow_list):
    """Parse --allow-finding args into set of (pattern_name, file, line) tuples."""
    allowed = set()
    for item in allow_list:
        parts = item.rsplit(":", 2)
        if len(parts) == 3:
            pname, fpath, lineno = parts
            try:
                allowed.add((pname, fpath, int(lineno)))
            except ValueError:
                print(f"error: invalid --allow-finding format: {item}", file=sys.stderr)
                sys.exit(2)
        else:
            print(f"error: --allow-finding must be pattern_name:file:line, got: {item}", file=sys.stderr)
            sys.exit(2)
    return allowed


def _message_rule_label(pattern_name, forbidden_strings):
    """Return a rule label for a message-scan finding that never carries the matched text.

    A tree-scan `forbidden_string:<value>` pattern name embeds the forbidden value
    itself, so it is replaced by the entry's index in the config's
    `forbidden_strings` list. Pattern names and the `forbidden_digest:sha256:<8 hex>...`
    label name the rule, not the text, and pass through unchanged.
    """
    prefix = "forbidden_string:"
    if pattern_name.startswith(prefix):
        value = pattern_name[len(prefix):]
        for idx, fs in enumerate(forbidden_strings):
            if fs == value:
                return f"forbidden_strings[{idx}]"
        return "forbidden_strings[?]"
    return pattern_name


def scan_message_file(config_path, message_path, pretty):
    """Scan one text file (a release tag's message) and return the exit code.

    Used by publish-to-github.sh for the annotated tag message, which becomes the
    public mirror's commit message and is not part of the staged tree.

    Differences from the tree scan, each deliberate:
    - Every rule applies: forbidden_patterns, forbidden_strings, forbidden_digests.
      `scan_exclude` and `pinned_files` describe tree paths and do not apply, and
      there is no size or binary skip, so the file cannot be silently passed over.
    - Any finding fails, whatever its severity (a warning-level rule such as an
      author email is still a hit in a public commit message).
    - `--allow-finding` is not accepted: fix the message instead.
    - Output names the rule, line and severity only, never the matched text.
      Rule names can themselves be internal (a codename rule), so the output
      still belongs in internal logs only.

    Exit codes: 0 clean, 1 at least one finding, 2 unreadable file or bad config.
    """
    cfg, compiled_patterns = load_config(config_path)
    forbidden_strings = cfg.get("forbidden_strings", [])
    forbidden_digest_set = frozenset(cfg.get("forbidden_digests") or [])

    # Read once up front: scan_file() swallows OSError and would report an
    # unreadable message as clean.
    try:
        with open(message_path, "rb") as f:
            f.read()
    except OSError as e:
        print(f"error: cannot read message file: {e.strerror}", file=sys.stderr)
        return 2

    raw = scan_file(
        message_path, "<tag-message>", compiled_patterns, forbidden_strings,
        forbidden_digest_set=forbidden_digest_set,
    )
    findings = [
        {
            "line": f["line"],
            "rule": _message_rule_label(f["pattern_name"], forbidden_strings),
            "severity": f["severity"],
        }
        for f in raw
    ]
    result = {"clean": not findings, "findings": findings}
    print(json.dumps(result, indent=2 if pretty else None))
    return 1 if findings else 0


def main():
    parser = argparse.ArgumentParser(description="Scan a directory tree for secrets.")
    parser.add_argument("--config", required=True, help="Path to YAML config file")
    parser.add_argument("--root", help="Root directory to scan")
    parser.add_argument("--message-file", metavar="PATH",
                        help="Scan one message file (e.g. a release tag message) instead of a tree. "
                             "All rules apply, scan_exclude/pinned_files do not, any finding fails, "
                             "and output names rules only, never matched text.")
    parser.add_argument("--strict", action="store_true", help="Exit 1 on any finding (including warnings)")
    parser.add_argument("--allow-finding", action="append", default=[], metavar="pattern_name:file:line",
                        help="Suppress a specific finding (repeatable)")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
    args = parser.parse_args()

    if bool(args.root) == bool(args.message_file):
        print("error: give exactly one of --root or --message-file", file=sys.stderr)
        sys.exit(2)

    if args.message_file:
        if args.allow_finding:
            print("error: --allow-finding is not accepted with --message-file", file=sys.stderr)
            sys.exit(2)
        sys.exit(scan_message_file(args.config, args.message_file, args.pretty))

    if not os.path.isdir(args.root):
        print(f"error: root directory not found: {args.root}", file=sys.stderr)
        sys.exit(2)

    cfg, compiled_patterns = load_config(args.config)
    exclude_patterns = cfg.get("scan_exclude", [])
    forbidden_strings = cfg.get("forbidden_strings", [])
    allowed = parse_allow(args.allow_finding)

    # Build the digest set (frozenset for fast O(1) lookup).
    # Empty frozenset when the key is absent — backward-compatible with configs
    # that don't define forbidden_digests.
    raw_digests = cfg.get("forbidden_digests") or []
    forbidden_digest_set = frozenset(raw_digests)

    # Build the pinned-files map {normalized_rel_path -> (expected_sha256, reason)}.
    # Empty when the key is absent — backward-compatible.
    pinned_files_map = {}
    for entry in (cfg.get("pinned_files") or []):
        norm = entry["path"].replace("\\", "/")
        pinned_files_map[norm] = (entry["sha256"], entry["reason"])

    all_findings = []

    for dirpath, dirnames, filenames in os.walk(args.root):
        # Sort for determinism
        dirnames.sort()
        for fname in sorted(filenames):
            full_path = os.path.join(dirpath, fname)
            rel_path = os.path.relpath(full_path, args.root)

            if matches_exclude(rel_path, exclude_patterns):
                continue

            try:
                size = os.path.getsize(full_path)
            except OSError:
                continue

            if size > MAX_FILE_SIZE:
                print(f"info: skipping large file ({size} bytes): {rel_path}", file=sys.stderr)
                continue

            # pinned_files gate.
            #
            # Resolved AFTER scan_exclude (scan_exclude wins: an excluded file is
            # skipped unconditionally, with no hash check) and AFTER the size cap
            # (an oversized file was already reported and skipped), but BEFORE
            # the binary-file skip and before `scan_file`, because a pinned file
            # is defined by content, not by file type.
            #
            # If the file's rel_path is in pinned_files_map:
            #   - Matching sha256   → skip the file (no scanning, no findings).
            #   - Different sha256  → EMIT a critical `pinned_file_hash_mismatch`
            #                         finding AND fall through to normal scanning,
            #                         so any secret the edit introduced also fires.
            #
            # "Skipped iff byte-equal to the pinned digest" is the audit property
            # the scanner itself enforces here.  scan_exclude cannot make that
            # guarantee, which is why vendored third-party content with
            # scanner-tripping prose belongs in pinned_files, not scan_exclude.
            norm_rel = rel_path.replace("\\", "/")
            if norm_rel in pinned_files_map:
                expected_sha, _reason = pinned_files_map[norm_rel]
                actual_sha = _sha256_of_file(full_path)
                if actual_sha is None:
                    # Unreadable (race / permissions).  Treat as a scan error:
                    # emit a mismatch finding naming the path so the operator
                    # notices, and skip reading it (scan_file would silently
                    # produce zero findings on an unreadable file).
                    all_findings.append({
                        "file": rel_path,
                        "line": 0,
                        "pattern_name": f"pinned_file_hash_mismatch:{norm_rel}",
                        "matched": "unreadable",
                        "severity": "critical",
                    })
                    continue
                if actual_sha == expected_sha:
                    # Byte-equal to the pin — scanner silence is authorised.
                    continue
                # Edited: emit the mismatch finding, then fall through and scan
                # the file like any other.  Both the mismatch and any secret
                # findings inside the edit appear in the result.
                all_findings.append({
                    "file": rel_path,
                    "line": 0,
                    "pattern_name": f"pinned_file_hash_mismatch:{norm_rel}",
                    "matched": f"expected={expected_sha} actual={actual_sha}",
                    "severity": "critical",
                })

            if is_binary(full_path):
                continue

            findings = scan_file(
                full_path, rel_path, compiled_patterns, forbidden_strings,
                forbidden_digest_set=forbidden_digest_set,
            )
            all_findings.extend(findings)

    # Apply allow-list
    filtered = [
        f for f in all_findings
        if (f["pattern_name"], f["file"], f["line"]) not in allowed
    ]

    has_critical = any(f["severity"] == "critical" for f in filtered)
    has_any = bool(filtered)

    clean = not has_critical and (not args.strict or not has_any)

    result = {"clean": clean, "findings": filtered}
    indent = 2 if args.pretty else None
    print(json.dumps(result, indent=indent))

    if has_critical or (args.strict and has_any):
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
