"""Acceptance fixtures for the public scan command."""

import csv
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED

from inventory import ParseWorkerPool, publish_results


CLI = Path(__file__).with_name("inventory.py")
SPRING = "import org.springframework.web.bind.annotation.*;\n"
GO = 'package app\nimport h "net/http"\n'


def controller(body, base="", suffix=""):
    """Build a minimal Spring MVC controller fixture."""
    return SPRING + f"{base}\n@RestController class Demo {suffix} {{ {body} }}"


def get(path):
    """Build a GET handler with a Java string literal for its path."""
    return '@GetMapping(' + json.dumps(path) + ') void read() {}'


class Acceptance(unittest.TestCase):
    """Exercise the CLI as a subprocess and assert its published output."""
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / "fixture"
        self.source.mkdir()
        self.out = self.base / "out"

    def fixture(self, **files):
        """Write fixture files using paths relative to the source directory."""
        for name, raw in files.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(raw, encoding="utf-8")

    def archive(self, extra=None):
        """Package the source fixture and optionally add custom ZIP entries."""
        path = self.base / "fixture.zip"
        with ZipFile(path, "w") as archive:
            for file in sorted(self.source.rglob("*")):
                if file.is_file():
                    archive.write(file, file.relative_to(self.source).as_posix())
            if extra:
                extra(archive)
        return path

    def scan(self, *args, source=None, code=0, config=None):
        """Invoke the CLI, check its exit status, and load its published artifacts."""
        command = [sys.executable, str(CLI), "scan", str(source or self.source), "--out", str(self.out), *args]
        if config is not None:
            path = self.base / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            command += ["--config", str(path)]
        before = set(self.out.glob("*"))
        process = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", env=os.environ | {"PYTHONUTF8": "1"})
        created = set(self.out.glob("*")) - before
        self.assertEqual(process.returncode, code, process.stderr + process.stdout)
        if code == 1:
            self.assertFalse(created)
            return
        self.assertEqual(len(created), 2)
        self.csv_path, = (path for path in created if path.suffix == ".csv")
        self.report_path = self.csv_path.with_suffix(".json")
        self.assertIn(self.report_path, created)
        self.csv = self.csv_path.read_bytes()
        header, *rows = csv.reader(self.csv.decode().splitlines())
        self.assertEqual(header, ["method", "uri", "service_name", "file_name"])
        self.rows = [tuple(row[:3]) for row in rows]
        self.file_names = [row[3] for row in rows]
        self.report = json.loads(self.report_path.read_text(encoding="utf-8"))
        self.assertEqual(self.file_names, [route["file_name"] for route in self.report["route_evidence"]])
        self.codes = {item["code"] for item in self.report["diagnostics"]}

    def test_missing_dependencies_fail_before_scanning(self):
        """An interpreter without packages reports a setup error and publishes no results."""
        self.fixture(**{"Demo.java": controller(get("/health"))})
        process = subprocess.run(
            [sys.executable, "-E", "-S", str(CLI), "scan", str(self.source), "--out", str(self.out)],
            capture_output=True, text=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(process.returncode, 1, process.stderr)
        self.assertIn("Parser dependencies could not be loaded", process.stderr)
        self.assertIn("tree-sitter-java", process.stderr)
        self.assertIn("python -m pip install .", process.stderr)
        self.assertFalse(self.out.exists())

    def test_console_run_uses_default_output_and_reports_parse_errors(self):
        """Use stdin as a Run console and verify partial results and stderr diagnostics."""
        self.fixture(**{"Demo.java": controller(get("/health")), "Bad.java": "class Bad {"})
        process = subprocess.run(
            [sys.executable, str(CLI)], cwd=self.base, input=f'"{self.source}"\n\n',
            capture_output=True, text=True, encoding="utf-8", timeout=20,
            env=os.environ | {"PYTHONUTF8": "1"},
        )
        self.assertEqual(process.returncode, 2, process.stderr)
        self.assertIn("Source directory or ZIP archive:", process.stdout)
        self.assertIn("Scan partial: 2 file(s) scanned, 1 route(s) found.", process.stdout)
        self.assertIn("[PARSE_ERROR] Source contains a syntax error.", process.stderr)
        output = self.base / "scan-results" / self.source.name
        csv_path, = output.glob("fixture_*.csv")
        self.assertIn("GET,/health,fixture,Demo.java", csv_path.read_text(encoding="utf-8"))

    def test_repeated_scans_preserve_previous_output(self):
        """Publish independent file pairs when scanning the same repository twice."""
        self.fixture(**{"Demo.java": controller(get("/first"))})
        self.scan()
        first_csv, first_report = self.csv_path, self.report_path
        original = first_csv.read_bytes(), first_report.read_bytes()
        self.fixture(**{"Demo.java": controller(get("/second"))})
        self.scan()
        self.assertRegex(self.csv_path.name, r"^fixture_\d{8}T\d{6}(?:_\d+)?\.csv$")
        self.assertNotEqual(self.csv_path, first_csv)
        self.assertNotEqual(self.report_path, first_report)
        self.assertEqual((first_csv.read_bytes(), first_report.read_bytes()), original)
        self.assertEqual(self.rows, [("GET", "/second", "fixture")])

    def test_same_second_publication_uses_numeric_suffix(self):
        """Use the shortest available name and preserve complete or partial earlier pairs."""
        self.out.mkdir()
        prefix = "fixture_20261201T010203"
        existing = self.out / f"{prefix}_2.json"
        existing.write_text("earlier report", encoding="utf-8")
        with patch("inventory.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 1, 1, 2, 3)
            first_csv, first_report = publish_results(self.out, "fixture", [], {"run": 1})
            second_csv, second_report = publish_results(self.out, "fixture", [], {"run": 2})
        self.assertEqual(clock.now.call_args_list, [((), {}), ((), {})])
        self.assertEqual(first_csv.name, f"{prefix}.csv")
        self.assertEqual(second_csv.name, f"{prefix}_3.csv")
        self.assertEqual(second_report, second_csv.with_suffix(".json"))
        self.assertEqual(json.loads(first_report.read_text(encoding="utf-8")), {"run": 1})
        self.assertEqual(existing.read_text(encoding="utf-8"), "earlier report")
        self.assertFalse((self.out / f"{prefix}_2.csv").exists())

    def test_console_run_reports_invalid_source(self):
        """Show fatal input errors on stderr when paths are entered interactively."""
        process = subprocess.run(
            [sys.executable, str(CLI)], input=f"{self.base / 'missing'}\n{self.out}\n",
            capture_output=True, text=True, encoding="utf-8", timeout=20,
            env=os.environ | {"PYTHONUTF8": "1"},
        )
        self.assertEqual(process.returncode, 1, process.stderr)
        self.assertIn("Source must be an existing directory or ZIP archive.", process.stderr)

    def test_AT01_spring_class_prefix(self):
        self.fixture(**{"Demo.java": controller(get("/orders/{id}"), '@RequestMapping("/api")'),
                        "application.properties": "spring.application.name=order-service"})
        self.scan()
        self.assertEqual(self.rows, [("GET", "/api/orders/{id}", "order-service")])
        self.assertEqual(self.file_names, ["Demo.java"])

    def test_AT02_arrays_constants_duplicates(self):
        body = ('static final String A="/a"; static final String B=A+"b";'
                '@RequestMapping(path={A,B},method={RequestMethod.GET,RequestMethod.POST}) void read() {}'
                '@GetMapping(A) void duplicate() {}')
        self.fixture(**{"Demo.java": controller(body)})
        self.scan()
        self.assertEqual(len(self.rows), 4)
        self.assertEqual(len(self.report["route_evidence"][0]["evidence"]), 2)
        self.assertIn("DUPLICATE_DECL", self.codes)

    def test_AT03_gin_nested_groups(self):
        self.fixture(**{"main.go": '''package app
import g "github.com/gin-gonic/gin"
func main() {
    r := g.Default()
    api := r.Group("/api")
    api.Group("/v1").GET("/users/:id", handler)
    business.GET("/ignored", handler)
}
'''})
        self.scan(config={"services": {".": "user-service"}})
        self.assertEqual(self.rows, [("GET", "/api/v1/users/{id}", "user-service")])
        self.assertEqual(self.file_names, ["main.go"])

    def test_AT04_servemux_patterns(self):
        self.fixture(**{"go.mod": "module demo\ngo 1.22", "main.go": GO + '''
const health = "GET " + "/health"
func main() {
    mux := h.NewServeMux()
    mux.HandleFunc(health, handler)
    h.Handle("/ready", handler)
}
'''})
        self.scan(config={"services": {".": "service"}})
        self.assertEqual(self.rows, [("GET", "/health", "service"), ("ANY", "/ready", "service")])

    def test_AT05_partial_parse(self):
        self.fixture(**{"Demo.java": controller(get("/ok") + "@GetMapping(runtime) void other() {}"),
                        "Bad.java": "class X { public void"})
        self.scan(code=2)
        self.assertEqual(len(self.rows), 1)
        self.assertTrue({"DYNAMIC_ROUTE", "PARSE_ERROR"} <= self.codes)

    def test_AT06_multiple_modules_and_zip(self):
        self.fixture(**{f"{module}/{name}": content for module in ("a", "b")
                        for name, content in {"pom.xml": "<project/>", "Demo.java": controller(get("/same"))}.items()})
        config = {"services": {"a": "first", "b": "second"}}
        self.scan(config=config)
        expected = self.csv
        self.assertEqual(len(self.rows), 2)
        self.scan(config=config, source=self.archive())
        self.assertEqual(self.csv, expected)

    def test_AT07_invalid_input_and_empty_scan(self):
        self.scan()
        self.assertEqual(self.csv, b"method,uri,service_name,file_name\n")
        self.scan(source=self.archive(lambda archive: archive.writestr("a/../escape", "")), code=1)
        self.scan(source=self.base / "missing", code=1)
        self.assertFalse((self.base / "escape").exists())

    def test_AT08_boot_profile_and_docs_endpoint(self):
        self.fixture(**{"Demo.java": controller(get("/orders")),
                        "application.properties": "server.servlet.context-path=/api\nspring.mvc.servlet.path=/app\n"
                                                  "springdoc.api-docs.path=/v3/api-docs",
                        "application-prod.properties": "server.servlet.context-path=/prod"})
        self.scan("--profile", "prod")
        self.assertEqual(self.rows, [("GET", "/prod/app/orders", "fixture")])
        self.assertIn("SOURCE_MISMATCH", self.codes)

    def test_AT09_swagger_and_source_alignment(self):
        self.fixture(**{"Demo.java": controller(get("/orders/{id}")),
                        "application.properties": "server.servlet.context-path=/api",
                        "swagger.yaml": "swagger: '2.0'\nbasePath: /api\npaths:\n  /orders/{orderId}:\n    get: {}"})
        self.scan()
        self.assertEqual(self.rows, [("GET", "/api/orders/{id}", "fixture")])
        self.assertEqual(self.file_names, ["Demo.java"])
        self.assertEqual(self.report["route_evidence"][0]["classification"], "both")

    def test_AT10_operation_servers(self):
        self.fixture(**{"openapi.json": json.dumps({
            "openapi": "3.1.0", "servers": [{"url": "https://example.org/base"}],
            "paths": {"/docs": {"get": {"servers": [{"url": "https://example.org/operation"}]}}}})})
        self.scan()
        self.assertEqual(self.rows, [("GET", "/operation/docs", "fixture")])
        self.assertEqual(self.file_names, ["openapi.json"])
        self.assertEqual(self.report["route_evidence"][0]["classification"], "spec_only")

    def test_AT11_differences_and_ambiguous_servers(self):
        self.fixture(**{"Demo.java": controller(get("/a")),
                        "openapi.yaml": """openapi: 3.0.3
paths:
  /a/:
    post: {}
  /b:
    get:
      servers: [{url: /v1}, {url: /v2}]
"""})
        self.scan(code=2)
        self.assertEqual(self.rows, [("GET", "/a", "fixture"), ("POST", "/a/", "fixture")])
        self.assertTrue({"SOURCE_MISMATCH", "CONFIG_AMBIGUITY"} <= self.codes)

    def test_AT12_references(self):
        self.fixture(**{"items.yaml": "item: {get: {}}\ncycle: {$ref: '#/cycle'}",
                        "openapi.yaml": """openapi: 3.1.0
paths:
  /ok: {$ref: 'items.yaml#/item'}
  /cycle: {$ref: 'items.yaml#/cycle'}
  /bad: {$ref: '../outside.yaml'}
  /remote: {$ref: 'https://example.org/ignored.yaml'}
"""})
        self.scan(code=2)
        self.assertEqual(self.rows, [("GET", "/ok", "fixture")])
        self.assertEqual(self.file_names, ["items.yaml"])
        self.assertEqual([d["code"] for d in self.report["diagnostics"]].count("REF_ERROR"), 3)

    def test_AT13_profile_documents_and_precedence(self):
        self.fixture(**{"Demo.java": controller(get("/ok")),
                        "application.yml": """server.servlet.context-path: /base
---
spring.config.activate.on-profile: prod
server.servlet.context-path: ${APP_CTX:/v2}
""",
                        "application-staging.properties": "server.servlet.context-path=/staging",
                        "application-prod.yml": "spring.mvc.servlet.path: /yaml",
                        "application-prod.properties": "spring.mvc.servlet.path=/properties"})
        self.scan("--profile", "prod")
        self.assertEqual(self.rows, [("GET", "/v2/properties/ok", "fixture")])
        self.assertIn("CONFIG_DEFAULT_USED", self.codes)
        self.scan("--profile", "staging,prod")
        self.assertEqual(self.rows, [("GET", "/staging/properties/ok", "fixture")])
        self.scan("--profile", "prod,staging")
        self.assertEqual(self.rows, [("GET", "/staging/properties/ok", "fixture")])

    def test_AT14_path_constraints(self):
        self.fixture(**{"Demo.java": controller(" ".join(
            get(uri).replace("read()", f"read{index}()") for index, uri in enumerate(
                ("/orders/{id}", "/orders/{id}/", "/items/{id:\\d+}", "/items/{itemId}"))))})
        self.scan()
        self.assertEqual(len(self.rows), 4)
        self.assertIn(("GET", "/items/{id:\\d+}", "fixture"), self.rows)

    def test_AT15_zip_budget(self):
        self.fixture(**{"Demo.java": controller(get("/ok"))})
        self.scan(source=self.archive(lambda archive: (
            archive.writestr("ratio.txt", "X" * 500_000, compress_type=ZIP_DEFLATED),
            archive.writestr("large.txt", "X" * (21 * 1024 * 1024), compress_type=ZIP_DEFLATED),
        )), code=2)
        self.assertEqual(len(self.rows), 1)
        self.assertIn("SECURITY_LIMIT_EXCEEDED", self.codes)

    def test_AT16_spring_inheritance(self):
        self.fixture(**{"Contract.java": SPRING + '''
@RequestMapping(path="/prefix",method=RequestMethod.GET)
interface Contract { @PostMapping("/item") void write(); }
''',
                        "Demo.java": controller("public void write() {}", suffix="implements Contract"),
                        "Other.java": controller(get("/unknown"), suffix="implements External")})
        self.scan(code=2)
        self.assertEqual(self.rows, [("GET", "/prefix/item", "fixture"), ("POST", "/prefix/item", "fixture")])
        self.assertEqual(self.file_names, ["Contract.java", "Contract.java"])
        self.assertTrue({"METHOD_CONDITION_DISJOINT", "DYNAMIC_ROUTE"} <= self.codes)

    def test_AT17_mux_host_and_dynamic_receiver(self):
        self.fixture(**{"go.mod": "module demo\ngo 1.23", "main.go": GO + '''
func main() {
    h.HandleFunc("GET host.example/assets/{name...}", handler)
    h.HandleFunc("GET /exact/{$}", handler)
}
func register(m *h.ServeMux) { m.HandleFunc("/dynamic", handler) }
'''})
        self.scan(code=2)
        self.assertEqual(self.rows, [("GET", "/assets/{name...}", "fixture"), ("GET", "/exact/{$}", "fixture")])
        self.assertEqual(self.report["route_evidence"][0]["evidence"][0]["host"], "host.example")
        self.assertTrue({"DYNAMIC_ROUTE", "ROUTE_HOST_CONDITION"} <= self.codes)

    def test_AT18_jobs_determinism(self):
        self.fixture(**{"app/Demo.java": controller(get("/ok")), "app/Bad.java": "class X {",
                        "app/openapi.yaml": "openapi: 3.1.0\npaths: {/ok: {get: {}}}"})
        self.scan("--jobs", "1", code=2)
        def stable_report():
            raw = self.report_path.read_bytes()
            import re
            return re.sub(rb'^  "duration_ms": \d+,\n', b"", raw, flags=re.M)
        expected = self.csv, stable_report()
        self.scan("--jobs", "4", code=2)
        self.assertEqual((self.csv, stable_report()), expected)
        self.assertEqual(self.report["files_scanned"], 3)
        self.assertEqual(self.report["route_evidence"][0]["evidence"][0]["file"], "app/openapi.yaml")

    def test_public_prefix_segment_and_shared_binding(self):
        self.fixture(**{"app/Demo.java": controller(get("/items")),
                        "app/application.properties": "server.servlet.context-path=/api",
                        "contracts/openapi.yaml": """openapi: 3.1.0
paths:
  /gateway/orders/items: {get: {}}
  /gateway/orders-extra/items: {get: {}}
"""})
        self.scan(config={"services": {"app": "orders"}, "specs": {"contracts/openapi.yaml": {
            "service_name": "orders", "path_mode": "public", "public_prefix": "/gateway/orders",
            "service_prefix": "/api"}}}, code=2)
        self.assertEqual(self.rows, [("GET", "/api/items", "orders")])
        self.assertEqual(self.report["route_evidence"][0]["classification"], "both")
        self.assertIn("SOURCE_MISMATCH", self.codes)

    def test_yaml_expansion_and_invalid_config(self):
        self.fixture(**{"app/Demo.java": controller(get("/unconfirmed")),
                        "app/application.yaml": "loop: &loop [*loop]",
                        "other/Demo.java": controller(get("/confirmed"))})
        self.scan(config={"services": {"app": "app", "other": "other"}}, code=2)
        self.assertEqual(self.rows, [("GET", "/confirmed", "other")])
        self.assertTrue({"SECURITY_LIMIT_EXCEEDED", "CONFIG_AMBIGUITY"} <= self.codes)

    def test_go_legacy_mux_and_gin_any(self):
        self.fixture(**{"go.mod": "module demo\ngo 1.23\ngodebug (\n httpmuxgo121=1\n)",
                        "main.go": GO + '''
import g "github.com/gin-gonic/gin"
func main() {
    var mux h.ServeMux
    mux.HandleFunc("/legacy/{literal}", handler)
    g.New().Any("/any/*filepath", handler)
}
'''})
        self.scan()
        self.assertEqual(len(self.rows), 10)
        self.assertIn(("ANY", "/legacy/{literal}", "fixture"), self.rows)
        self.assertIn(("CONNECT", "/any/*filepath", "fixture"), self.rows)

    def test_java_override_and_ambiguous_interfaces(self):
        self.fixture(**{"One.java": SPRING + '@RequestMapping("/one") interface One { @GetMapping("/base") void read(); }',
                        "Two.java": SPRING + '@RequestMapping("/two") interface Two { @GetMapping("/base") void read(); }',
                        "Ambiguous.java": SPRING + '@RestController class Ambiguous implements One, Two { public void read() {} }',
                        "Override.java": SPRING + '@RestController @RequestMapping("/override") class Override implements One {'
                                                    ' @PostMapping("/local") public void read() {} }'})
        self.scan(code=2)
        self.assertEqual(self.rows, [("POST", "/override/local", "fixture")])
        self.assertIn("DYNAMIC_ROUTE", self.codes)

    def test_java_enum_anonymous_class_and_static_import(self):
        """Handle final fields in enums and anonymous classes as well as static imports."""
        self.fixture(**{
            "Demo.java": (
                "import static java.util.Collections.emptyList;\n"
                + SPRING
                + """
enum Status {
    OK;
    final String label = "ok";
}
@RestController
class Demo {
    private static final String PATH = "/safe";
    private final Runnable task = new Runnable() {
        final String inner = "/ignored";
        public void run() {}
    };
    @GetMapping(PATH) void read() {}
}
"""
            ),
            "main.go": GO + """
import g "github.com/gin-gonic/gin"
func main() {
    matrix := [][]int{{1, 2}, {3, 4}}
    _ = matrix
    g.Default().GET("/go-ok", handler)
}
""",
        })
        self.scan()
        self.assertEqual(self.rows, [("GET", "/go-ok", "fixture"), ("GET", "/safe", "fixture")])

    def test_worker_pool_reuses_and_recovers_after_crash(self):
        """A persistent worker pool reuses processes and respawns cleanly after a worker dies."""
        java = controller(get("/ok")).encode("utf-8")
        yaml_doc = b"openapi: 3.1.0\npaths:\n  /spec:\n    get: {}\n"
        with ParseWorkerPool(1) as pool:
            first = pool.parse("Demo.java", java)
            self.assertIn("data", first)
            worker = pool._all[0]
            first_pid = worker.proc.pid

            second = pool.parse("openapi.yaml", yaml_doc)
            self.assertIn("data", second)
            self.assertEqual(worker.proc.pid, first_pid)

            # Simulate an unexpected worker death and verify automatic recovery.
            worker.proc.kill()
            worker.proc.wait()
            third = pool.parse("Demo.java", java)
            self.assertIn("data", third)
            self.assertNotEqual(worker.proc.pid, first_pid)


if __name__ == "__main__":
    unittest.main()
