"""Orchestrate offline HTTP route inventory scans and publish their results.

Directory and ZIP readers feed isolated parsers. The inventory layer resolves
service ownership and reconciles declarations before the CLI publishes the
CSV and its companion evidence report.

Author: Ethan Zeng
"""

import argparse
import codecs
from collections import deque
import csv
import errno
from functools import lru_cache
from importlib import import_module
from itertools import count
import io
import json
import os
from pathlib import Path, PurePosixPath
import queue
import re
import stat
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from time import monotonic
from unicodedata import normalize
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile, BadZipFile

from source_routes import join_paths, parse_source

MIB = 1024 * 1024
PARSE_LIMIT = 10 * MIB
ZIP_TOTAL = 512 * MIB
ZIP_MEMBER = 20 * MIB
ZIP_ENTRIES = 20_000
PARSE_TIMEOUT = 5
MODULES = frozenset({"go.mod", "pom.xml", "build.gradle", "build.gradle.kts"})
IGNORED_DIRS = frozenset({".git", "vendor", "target", "build"})
METHODS = frozenset("GET PUT POST DELETE OPTIONS HEAD PATCH TRACE CONNECT".split())
CONTRACT_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})
APP = re.compile(r"application(?:-([\w.-]+))?\.(yaml|yml|properties)$")
TOKEN = re.compile(r"\$\{([^{}]+)\}")
_PROP_CONT = re.compile(r"(?<!\\)((?:\\\\)*)\\\r?\n[ \t\f]*")
_PROP_ESC = re.compile(r"\\(u[0-9a-fA-F]{4}|.)")
_PROP_KV = re.compile(r"((?:\\.|[^\\\s=:])+)(?:\s*[=:]\s*|\s+)?(.*)")
_PROFILE_TOKENS = re.compile(r"[\w.-]+|[!&|(),]|\S")
_PROFILE_NAME = re.compile(r"[\w.-]+")
_GIN_PARAM = re.compile(r"(?<=/):([^/]+)")
_GO_VERSION = re.compile(r"(?m)^\s*go\s+1\.(\d+)")
_GO_GODEBUG = re.compile(r"(?m)^\s*godebug\s*(?:\(\s*)?httpmuxgo121\s*=\s*([01])")
_MUX_SPLIT = re.compile(r"[ \t]+")
_MUX_METHOD = re.compile(r"[!#$%&'*+.\^_`|~0-9A-Za-z-]+")
_MUX_SPACE = re.compile(r"\s")
_MUX_HOST_BAD = re.compile(r"[{}?#]")
_MUX_WILDCARD = re.compile(r"\{([^\W\d]\w*)(\.\.\.)?\}")
_OPENAPI_VER = re.compile(r"3\.[01]\.\d+(?:[-+].*)?")
_JSON_PTR_BAD_ESC = re.compile(r"~(?![01])")
_JSON_PTR_INDEX = re.compile(r"0|[1-9]\d*")
_SERVER_VAR = re.compile(r"[{}]")
_PATH_SHAPE_PARAM = re.compile(r"\{[\w.-]+\}")
_SLUG_RE = re.compile(r"[^\w.-]+")
_PROP_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "f": "\f"}


def path_basename(path):
    """Return the final segment of a slash-separated path."""
    return path.rsplit("/", 1)[-1]


class Limit(ValueError):
    """Signal an input or parser resource limit that allows a partial scan."""
    pass


def error_message(error):
    """Format an exception for the CLI or the scan report.

    Use portable errno names for OS errors because Windows can localize the
    associated system text. Retain paths and the native error code for debugging.
    """
    if not isinstance(error, OSError):
        return str(error)
    code = errno.errorcode.get(error.errno, "OS_ERROR")
    native_code = getattr(error, "winerror", None)
    location = f" for {error.filename!r}" if error.filename else ""
    detail = f", Windows error {native_code}" if native_code is not None else ""
    return f"File system operation failed{location} ({code}{detail})."


@lru_cache(maxsize=1)
def _bounded_loader(yaml):
    """Build and cache a SafeLoader subclass enforcing alias, depth, and node limits."""
    class BoundedLoader(yaml.SafeLoader):
        """Load YAML with SafeLoader semantics and explicit limits on aliases, depth, and expanded nodes.

        The limits apply before Python objects are constructed.
        """
        yaml_implicit_resolvers = {
            key: [(tag, regex) for tag, regex in resolvers if tag != "tag:yaml.org,2002:timestamp"]
            for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
        }

        def __init__(self, stream):
            """Initialize per-stream counters before PyYAML reads any documents."""
            super().__init__(stream)
            self.depth = self.aliases = self.nodes = 0

        def compose_node(self, parent, index):
            """Count syntax nodes and aliases while the YAML graph is being composed.

            Restore the depth counter even if composition fails.
            """
            self.depth += 1
            self.nodes += 1
            if self.check_event(yaml.AliasEvent):
                self.aliases += 1
            if self.depth > 64 or self.aliases > 50 or self.nodes > 100_000:
                raise Limit("YAML document exceeds the depth, alias, or node limit.")
            try:
                return super().compose_node(parent, index)
            finally:
                self.depth -= 1

        def construct_document(self, node):
            """Walk the composed graph before construction.

            Count repeated alias targets on every visit so recursive aliases and large alias
            expansions exhaust the budget.
            """
            remaining = 100_000
            stack = [(node, 1)]
            while stack:
                item, depth = stack.pop()
                remaining -= 1
                if remaining < 0 or depth > 64:
                    raise Limit("Expanded YAML document exceeds the node or depth limit.")
                if isinstance(item, yaml.MappingNode):
                    stack.extend((entry, depth + 1) for pair in item.value for entry in pair)
                elif isinstance(item, yaml.SequenceNode):
                    stack.extend((entry, depth + 1) for entry in item.value)
            return super().construct_document(node)

    return BoundedLoader


def parse_yaml(source, yaml):
    """Load YAML documents after checking syntax and alias expansion budgets."""
    return list(yaml.load_all(source, Loader=_bounded_loader(yaml)))


def parse_properties(source):
    """Parse Spring Boot properties into an ordered list of documents.

    Join continuation lines before splitting entries and decode escapes after the key and
    value are separated.
    """
    def decode(text):
        """Decode Java properties escapes, including Unicode escapes."""
        return _PROP_ESC.sub(lambda m:
                             chr(int(m[1][1:], 16)) if m[1].startswith("u") and len(m[1]) == 5
                             else _PROP_ESCAPES.get(m[1], m[1]), text)

    docs = [{}]
    source = _PROP_CONT.sub(r"\1", source)
    for line in source.splitlines():
        line = line.lstrip()
        if line in {"#---", "!---"}:
            docs.append({})
        elif line and not line.startswith(("#", "!")):
            match = _PROP_KV.match(line)
            if match:
                docs[-1][decode(match[1])] = decode(match[2])
    return docs


def _parse_payload(kind, raw, yaml):
    """Parse one raw file payload and return a structured worker reply dict."""
    try:
        if kind in {"java", "go"}:
            result = parse_source(kind, raw)
        else:
            source = raw.decode("utf-8-sig")
            if kind == "json":
                result = [json.loads(source)]
            elif kind == "properties":
                result = parse_properties(source)
            else:
                result = parse_yaml(source, yaml)
        return {"data": result}
    except (ValueError, TypeError, yaml.YAMLError, RecursionError) as error:
        mark = getattr(error, "problem_mark", None)
        return {"error": str(error), "line": mark.line + 1 if mark else getattr(error, "lineno", None),
                "limit": isinstance(error, (Limit, RecursionError))}


def parse_worker(kind):
    """Parse one file from standard input and write a JSON result to standard output.

    The parent process owns the timeout and can terminate this worker independently.
    """
    import yaml

    raw = sys.stdin.buffer.read()
    write_reply(_parse_payload(kind, raw, yaml))


def parse_worker_loop():
    """Serve length-framed parse requests over stdin/stdout until EOF."""
    import yaml

    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        header_line = stdin.readline()
        if not header_line:
            break
        header = json.loads(header_line)
        remaining = header["size"]
        chunks = []
        while remaining > 0:
            chunk = stdin.read(remaining)
            if not chunk:
                return
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = chunks[0] if len(chunks) == 1 else b"".join(chunks)
        reply = _parse_payload(header["kind"], raw, yaml)
        stdout.write(json.dumps(reply, ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n")
        stdout.flush()


def write_reply(result):
    """Write one JSON message to the worker protocol using encoding-independent ASCII."""
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=True, allow_nan=False).encode("ascii"))


def normalize_path(name):
    """Normalize an input-relative path before validation.

    Reject absolute paths, drive prefixes, and traversal segments after Unicode and
    separator normalization.
    """
    name = normalize("NFKC", name).replace("\\", "/")
    parts = name.rstrip("/").split("/")
    if any(not part or part in {".", ".."} or ":" in part or "\0" in part for part in parts):
        raise ValueError(f"Invalid relative path: {name!r}")
    return "/".join(parts)


def is_within(path, base):
    """Test ancestry on complete path segments. An empty base denotes the input root."""
    return not base or path == base or path.startswith(base + "/")


def is_ignored(path):
    """Identify generated, vendored, and test inputs outside the default scan scope."""
    return (not IGNORED_DIRS.isdisjoint(path.split("/"))
            or "/src/test/" in "/" + path + "/" or path.endswith("_test.go"))


def is_scan_input(path):
    """Select supported source files, module markers, and configuration or contract candidates."""
    if is_ignored(path):
        return False
    name = path_basename(path)
    return (name in MODULES
            or path.endswith((".java", ".go", ".json", ".yaml", ".yml"))
            or bool(APP.fullmatch(name)))


def read_bounded(stream, limit):
    """Read at most one byte beyond the limit to detect overflow without an unbounded read."""
    data = bytearray()
    while len(data) <= limit:
        chunk = stream.read(min(65536, limit + 1 - len(data)))
        if not chunk:
            return bytes(data)
        data.extend(chunk)
    raise Limit("Input exceeds the byte limit.")


def read_inputs(source, output, encoding, config_path, report):
    """Yield relative paths and bounded file contents from a directory or ZIP.

    Validate archive paths and member metadata before opening members, and read members
    without extracting them to disk.
    """
    if source.is_dir():
        for directory, dirs, names in os.walk(source, onerror=lambda error: report.add(
                "PARSE_ERROR", error_message(error), Path(error.filename).relative_to(source).as_posix())):
            folder = Path(directory)
            dirs[:] = sorted(name for name in dirs if not is_link(folder / name)
                             and (folder / name).resolve() != output
                             and not is_ignored((folder / name).relative_to(source).as_posix()))
            for name in sorted(names):
                path = folder / name
                rel = path.relative_to(source).as_posix()
                if is_scan_input(rel) and not is_link(path) and path.resolve() != config_path:
                    try:
                        with path.open("rb") as stream:
                            yield rel, read_bounded(stream, PARSE_LIMIT)
                    except Limit as error:
                        report.add("SECURITY_LIMIT_EXCEEDED", str(error), rel)
                    except OSError as error:
                        report.add("PARSE_ERROR", error_message(error), rel)
        return
    if not source.is_file() or not source.name.lower().endswith(".zip"):
        raise ValueError("Source must be an existing directory or ZIP archive.")
    with ZipFile(source, metadata_encoding=encoding) as archive:
        members = {}
        explicit = set()
        # Track implicit directories as well as explicit entries to catch file/directory collisions.
        for info in archive.infolist():
            path = normalize_path(info.orig_filename)
            directory = info.is_dir() or info.orig_filename.endswith("\\")
            mode = stat.S_IFMT(info.external_attr >> 16)
            if path in explicit or mode not in {0, stat.S_IFDIR, stat.S_IFREG} or info.flag_bits & 1:
                raise ValueError(f"Conflicting, linked or encrypted ZIP member: {path}")
            explicit.add(path)
            if path in members and (not directory or members[path] is not None):
                raise ValueError(f"Conflicting ZIP member: {path}")
            members[path] = None if directory else info
            for parent in PurePosixPath(path).parents:
                if str(parent) == ".":
                    break
                if members.setdefault(str(parent), None) is not None:
                    raise ValueError(f"Conflicting ZIP directory: {parent}")
        budget = ZIP_TOTAL
        for index, (path, info) in enumerate(sorted((p, members[p]) for p in explicit)):
            if index >= ZIP_ENTRIES:
                report.add("SECURITY_LIMIT_EXCEEDED", "ZIP archive exceeds the entry limit. Remaining entries were skipped.", path)
                break
            if info is None:
                continue
            if info.file_size > ZIP_MEMBER or info.file_size > 100 * max(info.compress_size, 1):
                report.add("SECURITY_LIMIT_EXCEEDED", "ZIP entry exceeds the size or compression ratio limit.", path)
                continue
            if info.file_size > budget:
                report.add("SECURITY_LIMIT_EXCEEDED", "ZIP archive exceeds the cumulative uncompressed size limit. Remaining entries were skipped.", path)
                break
            budget -= info.file_size
            if not is_scan_input(path):
                continue
            if info.file_size > PARSE_LIMIT:
                report.add("SECURITY_LIMIT_EXCEEDED", "File exceeds the maximum parser input size.", path)
                continue
            try:
                with archive.open(info) as stream:
                    yield path, read_bounded(stream, min(PARSE_LIMIT, info.file_size))
            except Limit as error:
                report.add("SECURITY_LIMIT_EXCEEDED", str(error), path)


def is_link(path):
    """Detect symbolic links and Windows reparse points before traversing an input path."""
    return bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400) or path.is_symlink()


class _ParseWorker:
    """Manage one persistent isolated parser subprocess with per-file timeout and crash recovery."""
    def __init__(self, timeout=PARSE_TIMEOUT):
        self.timeout = timeout
        self.proc = None

    def _ensure_started(self):
        if self.proc is None or self.proc.poll() is not None:
            self.close()
            self.proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "_parse_loop"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        return self.proc

    def parse(self, suffix, raw):
        proc = self._ensure_started()
        timed_out = threading.Event()

        def kill_on_timeout():
            timed_out.set()
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(self.timeout, kill_on_timeout)
        timer.daemon = True
        timer.start()
        header = json.dumps({"kind": suffix, "size": len(raw)}, ensure_ascii=True).encode("ascii") + b"\n"
        try:
            proc.stdin.write(header)
            if raw:
                proc.stdin.write(raw)
            proc.stdin.flush()
            line = proc.stdout.readline()
        except OSError:
            line = b""
        finally:
            timer.cancel()

        if timed_out.is_set():
            self.close()
            return {"error": "Parser exceeded the per-file time limit.", "limit": True}
        if not line:
            stderr_bytes = b""
            try:
                if proc.stderr:
                    stderr_bytes = proc.stderr.read()
            except OSError:
                pass
            returncode = proc.wait()
            self.close()
            stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
            return {"error": stderr_text.splitlines()[-1] if stderr_text else f"Parser exited {returncode}"}
        return json.loads(line)

    def close(self):
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass


class ParseWorkerPool:
    """Reuse up to max_workers persistent parser subprocesses across a scan."""
    def __init__(self, max_workers, timeout=PARSE_TIMEOUT):
        self._available = queue.SimpleQueue()
        self._all = []
        self._lock = threading.Lock()
        self._max_workers = max_workers
        self._timeout = timeout

    def _acquire(self):
        try:
            return self._available.get_nowait()
        except queue.Empty:
            worker = _ParseWorker(timeout=self._timeout)
            with self._lock:
                self._all.append(worker)
            return worker

    def parse(self, path, raw):
        if path_basename(path) in MODULES:
            return {"data": raw.decode("utf-8-sig", errors="replace")}
        suffix = path.rsplit(".", 1)[-1] if "." in path_basename(path) else ""
        worker = self._acquire()
        try:
            return worker.parse(suffix, raw)
        finally:
            self._available.put(worker)

    def close(self):
        with self._lock:
            workers = list(self._all)
            self._all.clear()
        for worker in workers:
            worker.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def parse_file(path, raw):
    """Parse module markers as text and dispatch other inputs to a disposable worker.

    Capture worker failures as structured diagnostics so remaining files can still be
    scanned.
    """
    name = path_basename(path)
    if name in MODULES:
        return {"data": raw.decode("utf-8-sig", errors="replace")}
    suffix = name.rsplit(".", 1)[-1] if "." in name else ""
    try:
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "_parse", suffix],
                              input=raw, capture_output=True, timeout=PARSE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"error": "Parser exceeded the per-file time limit.", "limit": True}
    if proc.returncode:
        return {"error": proc.stderr.decode("utf-8", errors="replace").strip().splitlines()[-1]
                if proc.stderr else f"Parser exited {proc.returncode}"}
    return json.loads(proc.stdout)


def path_depth(path):
    """Return the number of components in an input-relative directory."""
    return len(path.split("/")) if path else 0


def closest_root(path, roots):
    """Find the deepest configured directory that contains the path."""
    return max((root for root in roots if is_within(path, root)), key=path_depth, default="")


def parent_dir(path):
    """Return the parent of a slash-separated path, with an empty string for the root."""
    return path.rpartition("/")[0]


def load_config(path):
    """Load and validate optional service and contract mappings.

    Canonicalize keys before checking collisions so equivalent spellings cannot silently
    replace each other.
    """
    if path is None:
        return {}, {}, []
    with path.open("rb") as stream:
        payload = json.loads(read_bounded(stream, PARSE_LIMIT).decode("utf-8-sig"))
    if not isinstance(payload, dict) or set(payload) - {"services", "specs", "exclude_specs"}:
        raise ValueError("Configuration must be a JSON object with only services, specs, or exclude_specs keys.")
    services, specs, excluded = (payload.get("services", {}), payload.get("specs", {}),
                                 payload.get("exclude_specs", []))
    if not isinstance(services, dict) or not isinstance(specs, dict) or not isinstance(excluded, list):
        raise ValueError("Expected objects for services and specs, and an array for exclude_specs.")
    if any(not isinstance(v, str) or not v.strip() for v in services.values()):
        raise ValueError("Each service name must be a non-empty string.")
    def normalize_keys(mapping, allow_root=False):
        """Canonicalize mapping keys and reject duplicate normalized paths."""
        result = {}
        for key, value in mapping.items():
            path = "" if allow_root and key == "." else normalize_path(key)
            if path in result:
                raise ValueError(f"Conflicting config paths: {path}")
            result[path] = value
        return result

    services = normalize_keys(services, allow_root=True)
    for entry in specs.values():
        if (not isinstance(entry, dict) or set(entry) - {
                "service_name", "path_mode", "service_prefix", "public_prefix"}
                or any(not isinstance(v, str) for v in entry.values())
                or ("service_name" in entry and not entry["service_name"].strip())
                or entry.get("path_mode", "service") not in {"service", "relative", "public"}
                or any(not entry[k].startswith("/") for k in ("service_prefix", "public_prefix") if k in entry)
                or (entry.get("path_mode") == "public" and not {"service_prefix", "public_prefix"} <= entry.keys())):
            raise ValueError("Contract binding has an invalid field, path mode, or prefix.")
    if any(not isinstance(path, str) for path in excluded):
        raise ValueError("Each excluded contract path must be a string.")
    return services, normalize_keys(specs), [normalize_path(k) for k in excluded]


def record_key(record):
    """Serialize a record with sorted keys for deterministic tie-breaking."""
    return json.dumps(record, ensure_ascii=True, sort_keys=True)


def sort_field(value):
    """Build a sort key that orders missing fields before concrete values."""
    return (value is not None, value)


class Report:
    """Collect structured diagnostics and track whether any finding requires review."""
    def __init__(self):
        """Initialize an empty diagnostic list and a complete scan status."""
        self.diagnostics = []
        self.partial = False

    def add(self, code, message, file=None, line=None, *, review=True, **extra):
        """Record one diagnostic.

        Review findings mark the scan as partial, while informational findings leave its status
        unchanged.
        """
        self.diagnostics.append(dict(code=code, message=message, file=file, line=line, **extra))
        self.partial |= review


def flatten(data, prefix=""):
    """Convert nested YAML mappings to the dotted keys used by Spring configuration."""
    result = {}
    if isinstance(data, dict):
        for key, value in data.items():
            key = prefix + str(key)
            if isinstance(value, dict):
                result.update(flatten(value, key + "."))
            else:
                result[key] = value
    return result


def parse_profiles(value):
    """Parse an ordered profile list from a comma-separated value or YAML list."""
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return [name for item in value for name in parse_profiles(item)]
    return [item.strip() for item in value.split(",") if item.strip()] if isinstance(value, str) else []


def matches_profile(expr, chosen):
    """Evaluate the supported Spring profile expression grammar against active names.

    Parse nested groups explicitly and reject mixed operators without parentheses.
    """
    if not isinstance(expr, str):
        raise ValueError("Expected a profile expression")
    tokens = _PROFILE_TOKENS.findall(expr)
    index = 0

    def item():
        """Parse one profile name, negation, or parenthesized expression."""
        nonlocal index
        if index == len(tokens):
            raise ValueError("Incomplete profile expression")
        token = tokens[index]
        index += 1
        if token == "!":
            return not item()
        if token == "(":
            result = group()
            if index == len(tokens) or tokens[index] != ")":
                raise ValueError("Unclosed profile expression")
            index += 1
            return result
        if not _PROFILE_NAME.fullmatch(token):
            raise ValueError("Invalid profile expression")
        return token in chosen

    def group():
        """Evaluate one expression level while enforcing a consistent binary operator."""
        nonlocal index
        result = item()
        operator = None
        while index < len(tokens) and tokens[index] in {"&", "|", ","}:
            next_operator = "&" if tokens[index] == "&" else "|"
            if operator and operator != next_operator:
                raise ValueError("Mixed profile operators require parentheses")
            operator = next_operator
            index += 1
            right = item()
            result = (result and right) if operator == "&" else (result or right)
        return result

    result = group()
    if index != len(tokens):
        raise ValueError("Invalid profile expression")
    return result


SPRING_NAME = "spring.application.name"
PREFIX_KEYS = ("server.servlet.context-path", "spring.mvc.servlet.path")
ACTIVATION = "spring.config.activate.on-profile"
ACTIVE = "spring.profiles.active"


def resolve_boot_config(configs, requested, report):
    """Resolve the effective Spring Boot settings for one service.

    Merge active documents in precedence order, track value provenance, and report settings
    that cannot be resolved from local inputs.
    """
    entries = []
    for path, docs in configs:
        folder = parent_dir(path) or "."
        padded = "/" + path
        location = 3 if "/config/" in padded and "/resources/" not in padded else (
            2 if "/resources/config/" in padded else 1 if "/resources/" not in padded else 0)
        file_profile = APP.fullmatch(path_basename(path))[1]
        order_key = (location, folder, path.endswith(".properties"), path)
        entries.append((order_key, (location, folder), file_profile, path, docs))
    entries.sort(key=lambda entry: entry[0])

    baseline = {}
    for _, _, file_profile, _, docs in entries:
        if file_profile is None:
            for doc in docs:
                if ACTIVATION not in doc:
                    baseline.update(doc)
    chosen = requested or parse_profiles(baseline.get(ACTIVE))
    merged, origins = {}, {}
    uncertain = set()
    unresolved_profile = bool(not requested and ACTIVE in baseline
                              and (not chosen or any(not _PROFILE_NAME.fullmatch(name) for name in chosen)))
    if unresolved_profile:
        chosen = []
        report.add("CONFIG_AMBIGUITY", "Could not resolve active profiles from local Spring configuration.")
    active_set = set(chosen or ["default"])
    by_dir_profile = {}
    directories = sorted({entry[1] for entry in entries})
    for _, dir_key, file_profile, path, docs in entries:
        by_dir_profile.setdefault((dir_key, file_profile), []).append((path, docs))
    for directory in directories:
        for profile in [None, *dict.fromkeys(chosen)]:
            for path, docs in by_dir_profile.get((directory, profile), ()):
                for doc in docs:
                    try:
                        if ACTIVATION in doc and not matches_profile(doc[ACTIVATION], active_set):
                            continue
                    except (ValueError, RecursionError) as error:
                        report.add("CONFIG_AMBIGUITY", str(error), path)
                        uncertain.update(doc.keys() & {SPRING_NAME, *PREFIX_KEYS})
                        continue
                    merged.update(doc)
                    origins.update(dict.fromkeys(doc, path))
    if "spring.config.import" in merged:
        report.add("CONFIG_AMBIGUITY", "A Spring configuration import may change the effective settings.",
                   origins["spring.config.import"])
        uncertain.update((SPRING_NAME, *PREFIX_KEYS))
    if not requested:
        for _, _, file_profile, path, docs in entries:
            for doc in docs:
                relevant = {key for key in (SPRING_NAME, *PREFIX_KEYS) if key in doc and doc[key] != merged.get(key)}
                try:
                    inactive = ACTIVATION in doc and not matches_profile(doc[ACTIVATION], active_set)
                except (ValueError, RecursionError):
                    inactive = True
                if relevant and ((file_profile and file_profile not in chosen) or inactive):
                    report.add("CONFIG_AMBIGUITY", "Inactive profile can alter " + ", ".join(sorted(relevant)), path)
                    if unresolved_profile:
                        uncertain.update(relevant)

    def resolve(key, stack=()):
        """Resolve configuration placeholders recursively with bounded expansion and cycle
        detection.
        """
        if key in uncertain or key in stack or len(stack) >= 64:
            return None
        raw = merged.get(key, "")
        if not isinstance(raw, str):
            return None
        def replace(match):
            """Substitute a known configuration value or a declared default."""
            name, separator, default = match[1].partition(":")
            if name in merged:
                resolved = resolve(name, (*stack, key))
                return match[0] if resolved is None else resolved
            if separator:
                report.add("CONFIG_DEFAULT_USED", f"Using static default for {name}", origins[key], review=False)
                return default
            return match[0]
        for _ in range(64):
            updated = TOKEN.sub(replace, raw)
            if updated == raw:
                break
            if len(updated) > 65536:
                return None
            raw = updated
        return None if "${" in raw else raw

    resolved = {key: resolve(key) for key in (SPRING_NAME, *PREFIX_KEYS)}
    for key, value in resolved.items():
        if value is None or (key in PREFIX_KEYS and value and not value.startswith("/")):
            resolved[key] = None
            report.add("CONFIG_AMBIGUITY", f"Cannot determine {key}", origins.get(key))
    prefix = None if any(resolved[key] is None for key in PREFIX_KEYS) else join_paths(
        *(resolved[key] for key in PREFIX_KEYS))
    return resolved[SPRING_NAME], prefix, chosen, merged, origins


class Inventory:
    """Resolve service ownership and turn parsed declarations into an evidence-backed route inventory.

    Keep unresolved candidates in diagnostics and merge confirmed candidates after every
    adapter has run.
    """
    def __init__(self, report, input_name, parsed, config, requested, invalid_configs):
        """Index module and service roots, then compute one Spring configuration view per root.

        Keep unresolved names and prefixes distinct from absent settings so uncertain routes can
        be withheld.
        """
        self.report = report
        self.parsed = parsed
        self.services, self.specs, self.excluded = config
        self.modules = {parent_dir(path)
                        for path in parsed if path_basename(path) in MODULES}
        self.go_modules = sorted({parent_dir(path)
                                  for path in parsed if path_basename(path) == "go.mod"},
                                 key=path_depth, reverse=True)
        self.roots = self.modules | self.services.keys() | {""}
        self.roots_by_depth = sorted(self.roots, key=path_depth, reverse=True)
        configs = {}
        for path, docs in parsed.items():
            if APP.fullmatch(path_basename(path)):
                configs.setdefault(self.service_root(path), []).append((path, [flatten(doc) for doc in docs]))
        self.views = {root: resolve_boot_config(configs.get(root, []), requested, report)
                      for root in sorted(self.roots)}
        for path in invalid_configs:
            match = APP.fullmatch(path_basename(path))
            root = self.service_root(path)
            _, _, chosen, merged, origins = self.views[root]
            if match and (match[1] is None or match[1] in chosen):
                self.views[root] = (None, None, chosen, merged, origins)
        self.names = {}
        self.used = set()
        self.rows = []
        self.fallback = set()
        self.docs = set()
        for root in sorted(self.roots):
            mapped = closest_root(root, self.services)
            name = self.services.get(mapped, self.views[root][0])
            if name == "":
                name = path_basename(root) or input_name
                self.fallback.add(root)
            self.names[root] = name

    def service_root(self, path):
        """Return the most specific service or module root for an input file."""
        return next((root for root in self.roots_by_depth if is_within(path, root)), "")

    def add(self, file, kind, method, uri, raw, rule, *, relative=None, declaration_file=None, **extra):
        """Stage a confirmed route and its declaration evidence for reconciliation.

        Resolve service ownership using the registration file and attribute the evidence to the
        declaration file when they differ.
        """
        root = self.service_root(file)
        binding = self.specs.get(file, {}) if kind.startswith(("openapi", "swagger")) else {}
        name = binding.get("service_name", self.names[root])
        location = {k: v for k, v in extra.items() if k in {"line", "pointer"}}
        if not name:
            self.report.add("SERVICE_UNRESOLVED", "Cannot determine service name", file, **location)
            return
        if "service_name" not in binding:
            self.used.add(root)
        self.rows.append((name, method, uri, relative, root if "service_name" not in binding else None,
                          dict(source_type=kind, file=declaration_file or file, line=None, pointer=None,
                               raw_path=raw, prefix_rule=rule) | extra))

    def collect_go_routes(self, file, routes):
        """Resolve parsed Gin and ServeMux registrations into service-relative routes.

        Use Go module metadata to choose the ServeMux pattern grammar and preserve host
        constraints in evidence.
        """
        module = next((root for root in self.go_modules if is_within(file, root)), "")
        mod = self.parsed.get(join_paths(module, "go.mod").lstrip("/"), "")
        match = _GO_VERSION.search(mod)
        compat = _GO_GODEBUG.search(mod)
        modern = compat[1] == "0" if compat else int(match[1]) >= 22 if match else None
        for kind, methods, raw, prefix, line in routes:
            if raw is None or prefix is None or any(m not in METHODS for m in methods):
                self.report.add("DYNAMIC_ROUTE", "Could not resolve the router, HTTP method, or route path.", file, line,
                                route={"raw_path": raw, "methods": methods})
                continue
            if kind == "gin":
                uri = _GIN_PARAM.sub(r"{\1}", join_paths(prefix, raw))
                for method in methods:
                    self.add(file, "gin", method, uri, raw, "gin_group", line=line, relative=uri)
                continue
            if modern is None:
                self.report.add("CONFIG_AMBIGUITY", "Could not determine the ServeMux pattern syntax from Go module settings.", file, line)
                continue
            method, pattern, host = "ANY", raw, ""
            if modern and (" " in pattern or "\t" in pattern):
                method, pattern = _MUX_SPLIT.split(pattern, maxsplit=1)
            if "/" in pattern:
                host, tail = pattern.split("/", 1)
                uri = "/" + tail
            else:
                uri = ""
            if (not uri or not _MUX_METHOD.fullmatch(method)
                    or (modern and (_MUX_SPACE.search(pattern)
                                   or (host and (host.startswith(".") or _MUX_HOST_BAD.search(host)))
                                   or not valid_mux_path(uri)))):
                self.report.add("DYNAMIC_ROUTE", "Unsupported ServeMux pattern", file, line, route=raw)
                continue
            evidence = {"host": host} if host else {}
            if host:
                self.report.add("ROUTE_HOST_CONDITION", "ServeMux pattern restricts requests to a host.", file, line,
                                review=False, host=host, route=uri)
            self.add(file, "net/http", method.upper(), uri, raw,
                     "servemux_122" if modern else "servemux_121", line=line, relative=uri, **evidence)

    def collect_java_routes(self):
        """Resolve Spring MVC routes from the module type index.

        Walk the type hierarchy to find class and method mappings, combine their conditions, and
        apply the service prefix.
        """
        modules_by_depth = sorted(self.modules, key=path_depth, reverse=True)
        module_cache = {}

        def module(file):
            """Find the source module used to resolve Java type references."""
            cached = module_cache.get(file)
            if cached is None:
                matched = next((root for root in modules_by_depth if is_within(file, root)), None)
                cached = matched if matched is not None else self.service_root(file)
                module_cache[file] = cached
            return cached

        types = {}
        controllers = []
        for path, parsed in self.parsed.items():
            if not path.endswith(".java"):
                continue
            mod = module(path)
            for item in parsed:
                item["file"] = path
                item["_module"] = mod
                imported = set()
                for decl in item["imports"]:
                    parts = decl.rstrip(";").split()
                    if len(parts) >= 2 and parts[0] == "import" and parts[1] != "static":
                        imported.add(parts[1])
                item["_imported"] = imported
                types.setdefault((mod, item["name"]), []).append(item)
                if item["controller"]:
                    controllers.append(item)

        def ancestors(item):
            """Traverse parent types breadth-first within the source module.

            Return layers in lookup order and record unresolved parent references for review.
            """
            layers, missing = [], []
            seen = {id(item)}
            current = [item]
            while current:
                layer = []
                for child in current:
                    child_mod = child["_module"]
                    imported = child["_imported"]
                    for parent in child["parents"]:
                        short = parent.rsplit(".", 1)[-1]
                        matches = types.get((child_mod, short), [])
                        local = child["package"] + "." + short
                        candidates = {parent} if "." in parent else {local, *(
                            i[:-1] + short if i.endswith(".*") else i for i in imported)}
                        resolved = [m for m in matches if (m["package"] + "." + short) in candidates]
                        if len(resolved) == 1:
                            if id(resolved[0]) not in seen:
                                seen.add(id(resolved[0]))
                                layer.append(resolved[0])
                        elif short not in {"Serializable", "Cloneable", "AutoCloseable", "Object"}:
                            missing.append(parent)
                if layer:
                    layers.append(layer)
                current = layer
            return layers, sorted(set(missing))

        def nearest(layers, pick):
            """Select a mapping from the first matching hierarchy layer when its declarations agree."""
            for layer in layers:
                found = [(owner, result) for owner in layer if (result := pick(owner)) is not None]
                if found:
                    return found[0] if all(c[1][:2] == found[0][1][:2] for c in found) else (None, None)
            return None, None

        for item in controllers:
            file = item["file"]
            prefix = self.views[self.service_root(file)][1]
            layers, missing = ancestors(item)
            layers.insert(0, [item])
            owner, base = nearest(layers, lambda entry: entry["mapping"])
            ambiguous = owner is None and any(entry["mapping"] for layer in layers for entry in layer)
            signatures = sorted({name for layer in layers for entry in layer for name in entry["methods"]})
            if missing:
                self.report.add("DYNAMIC_ROUTE", "Cannot resolve inherited mapping types: " + ", ".join(missing),
                                file, item["line"], route={"controller": item["name"], "missing_prefix": base is None})
            for signature in signatures:
                owner, mapping = nearest(layers, lambda entry: entry["methods"].get(signature))
                if mapping is None:
                    if any(entry["methods"].get(signature) for layer in layers for entry in layer):
                        self.report.add("DYNAMIC_ROUTE", f"Ambiguous inherited method {signature}", file, item["line"])
                    continue
                paths, methods, line = mapping
                class_paths, class_methods, _ = base or ([""], [], None)
                if class_methods and methods and not set(class_methods).intersection(methods):
                    self.report.add("METHOD_CONDITION_DISJOINT", "Class-level and method-level Spring mappings declare disjoint HTTP method sets.",
                                    owner["file"], line, review=False)
                effective = sorted(set(class_methods + methods)) or ["ANY"]
                for parent in class_paths:
                    for path in paths:
                        if (ambiguous or (missing and base is None) or parent is None or path is None
                                or any(m not in METHODS | {"ANY"} for m in effective)
                                or "${" in (parent or "") + (path or "") or "#{" in (parent or "") + (path or "")):
                            self.report.add("DYNAMIC_ROUTE", "Cannot determine Spring mapping", owner["file"], line,
                                            route={"class_path": parent, "raw_path": path, "methods": effective})
                            continue
                        if prefix is None:
                            self.report.add("CONFIG_AMBIGUITY", "Cannot determine Spring route prefix", owner["file"],
                                            line, route=join_paths(parent, path))
                            continue
                        relative = join_paths(parent, path)
                        for method in effective:
                            self.add(file, "spring", method, join_paths(prefix, parent, path), path,
                                     "spring_boot", line=line, declaration_file=owner["file"],
                                     controller_file=file, class_path=parent, relative=relative)

    def resolve_path_item(self, file, pointer, item):
        """Follow Path Item references through already parsed local files.

        Decode JSON Pointers, enforce input-root confinement, and reject cycles without making
        network requests.
        """
        seen = set()
        while isinstance(item, dict) and "$ref" in item:
            ref = item["$ref"]
            if not isinstance(ref, str):
                raise ValueError("Invalid Path Item reference")
            parts = urlsplit(ref)
            if parts.scheme or parts.netloc or parts.query or parts.path.startswith(("/", "\\")):
                raise ValueError("Only local Path Item references are supported")
            if parts.path:
                pieces = file.split("/")[:-1]
                for piece in normalize("NFKC", unquote(parts.path)).replace("\\", "/").split("/"):
                    if piece == "..":
                        if not pieces:
                            raise ValueError("Path Item reference leaves the input root")
                        pieces.pop()
                    elif piece and piece != ".":
                        pieces.append(normalize_path(piece))
                file = "/".join(pieces)
            pointer = unquote(parts.fragment)
            identity = (file, pointer)
            if identity in seen:
                raise ValueError("Cyclic Path Item reference")
            seen.add(identity)
            if any(is_within(file, excluded) for excluded in self.excluded):
                raise ValueError("Excluded Path Item reference")
            docs = self.parsed.get(file)
            if not isinstance(docs, list) or not docs or pointer and not pointer.startswith("/"):
                raise ValueError("Missing Path Item reference or invalid JSON Pointer")
            item = docs[0]
            for token in pointer.split("/")[1:]:
                if _JSON_PTR_BAD_ESC.search(token):
                    raise ValueError("Invalid JSON Pointer escape")
                key = token.replace("~1", "/").replace("~0", "~")
                item = item[int(key)] if isinstance(item, list) and _JSON_PTR_INDEX.fullmatch(key) else item[key]
        if not isinstance(item, dict):
            raise ValueError("Path Item must be an object")
        return item, file, pointer

    def collect_contracts(self):
        """Discover Swagger and OpenAPI documents among parsed data files and emit their standard HTTP operations as route candidates.

        Keep reference locations and prefix rules in the evidence.
        """
        for file, docs in self.parsed.items():
            if not file.endswith((".yaml", ".yml", ".json")) or any(
                    is_within(file, excluded) for excluded in self.excluded):
                continue
            for doc in docs:
                if not isinstance(doc, dict):
                    continue
                if str(doc.get("swagger")) == "2.0":
                    kind = "swagger2"
                elif _OPENAPI_VER.fullmatch(str(doc.get("openapi"))):
                    kind = "openapi3"
                else:
                    continue
                binding = self.specs.get(file, {})
                if "service_name" in binding:
                    self.docs.update(root for root, name in self.names.items() if name == binding["service_name"])
                else:
                    self.docs.add(self.service_root(file))
                paths = doc.get("paths", {})
                if not isinstance(paths, dict):
                    self.report.add("PARSE_ERROR", "Contract paths must be an object", file, pointer="/paths")
                    continue
                for uri, item in paths.items():
                    if not isinstance(uri, str) or not uri.startswith("/"):
                        continue
                    pointer = "/paths/" + uri.replace("~", "~0").replace("/", "~1")
                    try:
                        item, ref_file, ref_pointer = self.resolve_path_item(file, pointer, item)
                    except (ValueError, KeyError, IndexError, TypeError, RecursionError) as error:
                        self.report.add("REF_ERROR", str(error), file, pointer=pointer)
                        continue
                    for key, operation in item.items():
                        if key not in CONTRACT_METHODS or (key == "trace" and kind == "swagger2"):
                            continue
                        op_pointer = pointer + "/" + key
                        if not isinstance(operation, dict):
                            self.report.add("PARSE_ERROR", "Contract operation must be an object",
                                            file, pointer=op_pointer)
                            continue
                        fixed, rule, problem = self.resolve_contract_uri(file, uri, kind, doc, item, operation)
                        if problem:
                            self.report.add(problem, "Cannot determine contract service path", file,
                                            pointer=op_pointer, route={"method": key.upper(), "raw_path": uri})
                            continue
                        evidence = {"reference_file": ref_file, "reference_pointer": ref_pointer + "/" + key
                                    } if (ref_file, ref_pointer) != (file, pointer) else {}
                        relative = uri
                        if rule == "public":
                            relative = uri[len(binding["public_prefix"].rstrip("/")):] or "/"
                        self.add(file, kind, key.upper(), fixed, uri, rule,
                                 relative=relative, pointer=op_pointer, **evidence)

    def resolve_contract_uri(self, file, uri, kind, doc, item, operation):
        """Map a contract path to a service URI using the selected path mode.

        For OpenAPI server prefixes, honor operation, Path Item, and document scope in that
        order.
        """
        binding = self.specs.get(file, {})
        mode = binding.get("path_mode", "service")
        prefix = binding.get("service_prefix")
        if mode == "public":
            external = binding["public_prefix"].rstrip("/")
            if external and uri != external and not uri.startswith(external + "/"):
                return None, mode, "SOURCE_MISMATCH"
            suffix = uri[len(external):]
            return join_paths(prefix, suffix), mode, None
        if prefix is None and mode == "relative":
            root = self.service_root(file)
            service = binding.get("service_name")
            roots = [r for r, name in self.names.items() if service and name == service]
            prefix = self.views[roots[0] if len(roots) == 1 else root][1] if not service or len(roots) == 1 else None
        if prefix is None and mode == "service":
            if kind == "swagger2":
                prefix = doc.get("basePath", "/")
            else:
                servers = operation.get("servers", item.get("servers", doc.get("servers", [])))
                try:
                    if not isinstance(servers, list):
                        raise ValueError("Invalid servers")
                    prefixes = set()
                    for server in servers:
                        url = server["url"]
                        if not isinstance(url, str) or _SERVER_VAR.search(url):
                            raise ValueError("Unresolved server URL")
                        path = urlsplit(url).path
                        prefixes.add(path.rstrip("/") or "/")
                    prefix = next(iter(prefixes)) if len(prefixes) == 1 else "/" if not prefixes else None
                except (ValueError, TypeError, KeyError):
                    prefix = None
        if not isinstance(prefix, str) or not prefix.startswith("/"):
            return None, mode, "CONFIG_AMBIGUITY"
        return join_paths(prefix, uri), mode, None

    def merge_routes(self):
        """Reconcile source and contract routes, rank their evidence, and return a sorted inventory.

        Match ordinary single-segment parameters by shape and preserve distinct methods,
        constraints, and trailing slashes.
        """
        for root, (_, _, _, config, origins) in sorted(self.views.items()):
            if root not in self.docs:
                for key in ("springdoc.api-docs.path", "springfox.documentation.swagger.v2.path"):
                    if key in config:
                        self.report.add("SOURCE_MISMATCH", "An API documentation endpoint is configured, but no local contract was found.",
                                        origins[key], review=False)
        groups = {}
        for root in sorted(self.used):
            if self.names[root]:
                groups.setdefault(self.names[root], []).append(root)
            if root in self.fallback:
                self.report.add("SERVICE_NAME_FALLBACK", f"Using module directory name {self.names[root]}",
                                root or None, review=False)
        conflicts = {root for roots in groups.values() if len(roots) > 1
                     and not all(root in self.services for root in roots) for root in roots}
        entries, compared = {}, {}
        for service, method, uri, relative, root, evidence in self.rows:
            if root in conflicts:
                self.report.add("SERVICE_UNRESOLVED", f"Multiple service roots resolve to {service}",
                                evidence["file"], evidence["line"], route={"uri": uri, "method": method})
                continue
            is_spec = evidence["source_type"] in {"swagger2", "openapi3"}
            shape = path_shape(uri)
            entries.setdefault((service, shape, method), []).append((is_spec, uri, evidence))
            for key in (("method_or_slash", service, shape.rstrip("/") or "/"),
                        ("prefix", service, method, path_shape(relative).rstrip("/") or "/")):
                compared.setdefault(key, {}).setdefault(is_spec, set()).add((method, shape))
        for key, sides in sorted(compared.items()):
            if len(sides) == 2 and sides[False] != sides[True]:
                self.report.add("SOURCE_MISMATCH", "Source and contract declarations differ", review=False,
                                route={"service_name": key[1], "source": sorted(sides[False]),
                                       "spec": sorted(sides[True])})
        result = []
        for (service, _, method), items in entries.items():
            # Use the same primary declaration for the URI and filename.
            is_spec, uri, primary = min(items, key=lambda item: (item[0], item[1], item[2]["file"]))
            declaration_file = primary.get("reference_file", primary["file"])
            evidence = sorted((item[2] for item in items), key=lambda item: (
                item["source_type"], item["file"], sort_field(item["line"]),
                sort_field(item["pointer"]), record_key(item)))
            kinds = {item[0] for item in items}
            if len(items) > len(kinds):
                self.report.add("DUPLICATE_DECL", "Multiple equivalent declarations resolve to the same route.", review=False,
                                route={"service_name": service, "method": method, "uri": uri},
                                locations=evidence)
            result.append(dict(service_name=service, uri=uri, method=method,
                               file_name=path_basename(declaration_file),
                               classification="both" if len(kinds) == 2 else "spec_only" if is_spec else "source_only",
                               evidence=evidence))
        return sorted(result, key=lambda item: (item["service_name"], item["uri"], item["method"]))


def valid_mux_path(uri):
    """Validate ServeMux wildcard placement and reject repeated wildcard names."""
    seen = set()
    parts = uri.split("/")
    for index, part in enumerate(parts):
        if "{" not in part and "}" not in part:
            continue
        if part == "{$}" and index == len(parts) - 1:
            continue
        match = _MUX_WILDCARD.fullmatch(part)
        if not match or match[1] in seen or match[2] and index != len(parts) - 1:
            return False
        seen.add(match[1])
    return True


def path_shape(uri):
    """Build a comparison key that ignores ordinary parameter names while preserving
    constrained and multi-segment parameters.
    """
    return "/".join("{}" if _PATH_SHAPE_PARAM.fullmatch(part) else part for part in uri.split("/"))


def publish_results(output, repo_name, evidence, payload):
    """Publish a CSV and report under a shared repository name and timestamp.

    Stage both files in the output directory. Hard links publish them without
    replacing existing destinations. On a same-second collision, try the next
    numeric suffix. Publish the report last to mark the pair complete.
    """
    slug = _SLUG_RE.sub("-", repo_name).strip("._-")[:64] or "repository"
    timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    prefix = f"{slug}_{timestamp}"
    with tempfile.TemporaryDirectory(dir=output, prefix=".api-inventory-") as temporary:
        stage = Path(temporary)
        staged_csv = stage / "inventory.csv"
        staged_report = stage / "report.json"
        with staged_csv.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            columns = ("method", "uri", "service_name", "file_name")
            writer.writerow(columns)
            writer.writerows(tuple(row[column] for column in columns) for row in evidence)
        staged_report.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                                 encoding="utf-8", newline="\n")
        for sequence in count(1):
            stem = prefix if sequence == 1 else f"{prefix}_{sequence}"
            csv_path = output / f"{stem}.csv"
            report_path = output / f"{stem}.json"
            try:
                os.link(staged_csv, csv_path)
            except FileExistsError:
                continue
            try:
                os.link(staged_report, report_path)
            except OSError as error:
                csv_path.unlink()
                if isinstance(error, FileExistsError):
                    continue
                raise
            return csv_path, report_path


def scan(args, *, interactive=False):
    """Run input discovery, bounded parsing, route extraction, reconciliation, and publication.

    Consume parsing results in submission order for deterministic content.
    Each scan publishes its own pair of files, even when scans share an output directory.
    """
    started = monotonic()
    output = args.out.resolve()
    source = args.source.resolve()
    if output == source or source.is_file() and output in source.parents:
        raise ValueError("Choose an output directory separate from the scan source.")
    output.mkdir(parents=True, exist_ok=True)
    config_path = args.config.resolve() if args.config else None
    config = load_config(config_path)
    if args.zip_encoding:
        codecs.lookup(args.zip_encoding)
    requested = parse_profiles(args.profile)
    if args.profile is not None and (not requested or any(not _PROFILE_NAME.fullmatch(p) for p in requested)):
        raise ValueError("Expected a comma-separated list of valid Spring Boot profile names.")
    report = Report()
    parsed = {}
    invalid_configs = set()
    count = 0
    with ParseWorkerPool(args.jobs) as workers, ThreadPoolExecutor(max_workers=args.jobs) as pool:
        pending = deque()

        def collect_result():
            """Collect the oldest submitted result and classify parser errors before indexing
            successful results.
            """
            path, future = pending.popleft()
            result = future.result()
            if "error" in result:
                if APP.fullmatch(path_basename(path)):
                    invalid_configs.add(path)
                report.add("SECURITY_LIMIT_EXCEEDED" if result.get("limit") else "PARSE_ERROR",
                           result["error"], path, result.get("line"))
            elif isinstance(result["data"], dict) and "error_line" in result["data"]:
                report.add("PARSE_ERROR", "Source contains a syntax error.", path, result["data"]["error_line"])
            else:
                parsed[path] = result["data"]

        for path, raw in read_inputs(source, output, args.zip_encoding, config_path, report):
            count += 1
            pending.append((path, pool.submit(workers.parse, path, raw)))
            # Bound queued file contents and preserve input order when collecting failures.
            if len(pending) >= args.jobs:
                collect_result()
        while pending:
            collect_result()
    name = source.stem if source.is_file() else source.name
    invalid_configs.update(item["file"] for item in report.diagnostics if item["file"]
                           and APP.fullmatch(path_basename(item["file"])))
    inventory = Inventory(report, name or "root", dict(sorted(parsed.items())), config, requested,
                          invalid_configs)
    inventory.collect_java_routes()
    for path, data in inventory.parsed.items():
        if path.endswith(".go"):
            inventory.collect_go_routes(path, data)
    inventory.collect_contracts()
    evidence = inventory.merge_routes()
    active_views = {tuple(inventory.views[root][2]) for root in inventory.used}
    if not active_views:
        active_views = {tuple(view[2]) for view in inventory.views.values() if view[2]}
    effective_profile = (list(next(iter(active_views))) if len(active_views) == 1 else list(requested))
    payload = dict(status="partial" if report.partial else "complete", files_scanned=count,
                   apis_found=len(evidence), effective_profile=effective_profile,
                   duration_ms=round((monotonic() - started) * 1000), route_evidence=evidence,
                   diagnostics=sorted(report.diagnostics, key=lambda item: (
                       item["code"], sort_field(item["file"]), sort_field(item["line"]),
                       item["message"], record_key(item))))
    csv_path, report_path = publish_results(output, name or "root", evidence, payload)
    print(f"CSV inventory: {csv_path}", flush=True)
    print(f"Scan report: {report_path}", flush=True)
    if interactive:
        print(f"Scan {payload['status']}: {count} file(s) scanned, {len(evidence)} route(s) found.",
              flush=True)
        if report.partial:
            for diagnostic in payload["diagnostics"]:
                location = diagnostic["file"] or "scan"
                if diagnostic["line"] is not None:
                    location += f":{diagnostic['line']}"
                print(f"{location} [{diagnostic['code']}] {diagnostic['message']}", file=sys.stderr)
    return 2 if report.partial else 0


def positive_int(value):
    """Validate a positive integer CLI argument."""
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def check_dependencies():
    """Verify parser imports once before starting the scan.

    Import each module to detect missing packages and native extension load
    failures. A broken runtime is a CLI error, independent of source syntax.
    """
    modules = {
        "yaml": "PyYAML",
        "tree_sitter": "tree-sitter",
        "tree_sitter_java": "tree-sitter-java",
        "tree_sitter_go": "tree-sitter-go",
    }
    unavailable = []
    for module, package in modules.items():
        try:
            import_module(module)
        except (ImportError, OSError) as error:
            unavailable.append(f"{package} ({error})")
    if unavailable:
        packages = ", ".join(unavailable)
        raise ValueError(
            f"Parser dependencies could not be loaded: {packages}. "
            "From the API Inventory project directory, run 'python -m pip install .' "
            "with the same Python interpreter used to run the scan."
        )


def prompt_scan_args():
    """Read scan paths from an interactive run console.

    Accept paths pasted with surrounding double quotes and use a predictable
    output directory under the working directory when no output is supplied.
    """
    try:
        source = input("Source directory or ZIP archive: ").strip().strip('"')
        if not source:
            raise ValueError("Enter a source directory or ZIP archive.")
        name = Path(source).resolve().name or "source"
        default_output = Path("scan-results") / name
        output = input(f"Output directory [{default_output}]: ").strip().strip('"')
    except EOFError as error:
        raise ValueError("No console input is available. Supply the scan command and paths as arguments.") from error
    return ["scan", f"--out={output or default_output}", "--", source]


def main(*, interactive=False):
    """Define the public scan command and map fatal input or publication failures to
    exit code 1.
    """
    parser = argparse.ArgumentParser(
        prog="api-inventory",
        description="Inventory HTTP routes in local Java and Go projects.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser(
        "scan",
        help="Scan a source directory or ZIP archive.",
        description="Write a CSV route inventory and a JSON evidence report.",
    )
    command.add_argument("source", type=Path, help="Source directory or ZIP archive.")
    command.add_argument("--out", type=Path, required=True, metavar="DIR",
                         help="Directory for the uniquely named CSV and JSON scan results.")
    command.add_argument("--config", type=Path, metavar="FILE",
                         help="JSON file with service and contract mappings.")
    command.add_argument("--profile", metavar="PROFILES",
                         help="Ordered, comma-separated list of active Spring Boot profiles.")
    command.add_argument("--jobs", type=positive_int, default=min(os.cpu_count() or 1, 8), metavar="N",
                         help="Maximum number of concurrent parser workers (default: up to 8 CPU cores).")
    command.add_argument("--zip-encoding", metavar="ENCODING",
                         help="Filename encoding for ZIP entries without the UTF-8 flag.")
    try:
        args = parser.parse_args(prompt_scan_args() if interactive else None)
        check_dependencies()
        return scan(args, interactive=interactive)
    except KeyboardInterrupt:
        print("\napi-inventory: Scan interrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError, LookupError, BadZipFile, NotImplementedError) as error:
        print(f"api-inventory: {error_message(error)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "_parse":
        parse_worker(sys.argv[2])
    elif len(sys.argv) == 2 and sys.argv[1] == "_parse_loop":
        parse_worker_loop()
    else:
        sys.exit(main(interactive=len(sys.argv) == 1))
