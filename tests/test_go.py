"""The Go runner (SPEC §12A): reading `go test -json`, the card, and real runs.

The real runs need `go` on PATH and are skipped without it, unless SEAMSPEC_REQUIRE_GO=1 (set in CI), which
turns the skip into a failure. Nothing is downloaded: the test module has no dependencies.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from seamspec import brief, chat_review, review
from seamspec.cli import _verify_staged, app
from seamspec.core import (
    failtext,
    formatting,
    lifecycle,
    redgreen,
    reports,
    runners,
    snapshot,
    testview,
    trust,
    verifier,
)
from seamspec.core.config import load_config, parse_config
from seamspec.core.models import InvStatus
from seamspec.core.store import Store
from seamspec.installers import ci, lint_exclusions, scaffold

from .conftest import git
from .test_venvcopy import IMPORTED, SHOW, TRIPLE, break_staged, make_project
from .verify_helpers import write_locked

ONE, TWO = "inv_00000001", "inv_00000002"
PKG = f"example.com/demo/internal/seamspec/{ONE}"
HARNESS = {ONE: f"internal/seamspec/{ONE}/seamspec_test.go"}
cli = CliRunner()


def stream(*events: dict) -> str:
    return "\n".join(json.dumps({"Package": PKG, **e} if "ImportPath" not in e else e) for e in events)


def said(test: str, text: str, kind: str = "") -> dict:
    return {
        "Action": "output",
        "Output": text + "\n",
        **({"Test": test} if test else {}),
        **({"OutputType": kind} if kind else {}),
    }


def test(action: str, name: str = "") -> dict:
    return {"Action": action, **({"Test": name} if name else {})}


test.__test__ = False  # type: ignore[attr-defined]


def failures(*events: dict) -> list[tuple[int | None, str]]:
    found = reports.go_test_checks(stream(*events), HARNESS).get(ONE, [])
    return [(c.line, c.message) for c in found]


# --- which rules passed ---


def test_a_test_whose_subtests_were_all_skipped_did_not_pass() -> None:
    """Go reports the test around them as passed (Gemini, R21-F02)."""

    def parse(sub: str) -> reports.Attribution | None:
        events = [test("run", "TestX"), test("run", "TestX/a"), test(sub, "TestX/a"), test("pass", "TestX")]
        return reports.go_test_json(stream(*events, test("pass")), [ONE])[0]

    assert parse("skip") == (set(), {ONE}) and parse("pass") == (set(), set())
    same_start = [test("run", "TestX"), test("run", "TestXY"), test("skip", "TestXY"), test("pass", "TestX")]
    assert reports.go_test_json(stream(*same_start, test("pass")), [ONE])[0] == (set(), set())


def test_a_name_with_a_slash_is_not_a_subtest_of_another() -> None:
    """`t.Run("a", …)` then `t.Run("a/b", …)`: Go keeps the slash as it is (Gemini, R23-F10)."""
    a, b = ([test("run", n), test(result, n)] for n, result in (("TestX/a", "pass"), ("TestX/a/b", "skip")))
    events = [test("run", "TestX"), *a, *b, test("pass", "TestX"), test("pass")]
    assert reports.go_test_json(stream(*events), [ONE])[0] == (set(), set())
    waits = [a[0], test("pause", "TestX/a"), *b, test("cont", "TestX/a"), a[1]]  # in parallel (Copilot on #145)
    events = [test("run", "TestX"), *waits, test("pass", "TestX"), test("pass")]
    assert reports.go_test_json(stream(*events), [ONE])[0] == (set(), set())
    holds = [a[0], test("pause", "TestX/a"), test("cont", "TestX/a"), *b, a[1]]  # now it really is one of its own
    events = [test("run", "TestX"), *holds, test("pass", "TestX"), test("pass")]
    assert reports.go_test_json(stream(*events), [ONE])[0] == (set(), {ONE})
    said_why = [said(n, f"    seamspec_test.go:{line}: why") for n, line in (("TestX/a", 8), ("TestX/a/b", 9))]
    failed = [a[0], said_why[0], test("fail", "TestX/a"), b[0], said_why[1], test("fail", "TestX/a/b")]
    events = [test("run", "TestX"), *failed, test("fail", "TestX"), test("fail")]
    assert failures(*events) == [(8, "why"), (9, "why")]  # each has its own message (Copilot on #145)


def test_any_character_in_a_message_keeps_the_report_whole() -> None:
    """Go writes U+0085 as it is, and `str.splitlines` splits there (Copilot on #145)."""
    told = json.dumps({"Package": PKG, **said("TestX", "    x_test.go:3: a\x85b\x1cc")}, ensure_ascii=False)
    whole = [stream(test("run", "TestX")), told, stream(test("pass", "TestX"), test("pass"))]
    assert reports.go_test_json("\n".join(whole) + "\n", [ONE])[0] == (set(), set())
    view = card('func TestX(t *testing.T) {\n\tname := "a\x85b\x0cc"\n\tt.Fatal(name)\n}')
    assert [(c.line, c.text) for c in view.checks] == [(9, "t.Fatal(name)")]


@pytest.mark.parametrize(
    ("inputs", "counts"), [([], False), ([("FuzzX/seed#0", "skip")], False), ([("FuzzX/seed#0", "pass")], True)]
)
def test_a_fuzz_test_counts_only_when_an_input_ran(inputs: list[tuple[str, str]], counts: bool) -> None:
    """Without one, Go never calls the check and reports the fuzz test as passed (Gemini, R23-F01)."""
    ran = [e for name, result in inputs for e in (test("run", name), test(result, name))]
    events = [test("run", "FuzzX"), *ran, test("pass", "FuzzX"), test("pass")]
    assert reports.go_test_json(stream(*events), [ONE])[0] == (set(), set() if counts else {ONE})


def test_an_event_cut_off_in_its_line_is_not_build_noise() -> None:
    """After a complete run of the same package it was read as plain text (Copilot on #143)."""
    done = stream(test("run", "TestX"), test("pass", "TestX"), test("pass"))
    assert reports.go_test_json(done + "\n# go: some note\n", [ONE])[0] == (set(), set())
    assert reports.go_test_json(done + '\n{"Action":"start","Pack', [ONE])[0] is None


def test_compiler_messages_reach_the_output() -> None:
    event = {"ImportPath": "m/calc", "Action": "build-output", "Output": "calc/calc.go:3:1: syntax error\n"}
    text = reports.go_test_json(stream(event, {"Action": "fail", "FailedBuild": "m/calc"}), [ONE])[1]
    assert "calc/calc.go:3:1: syntax error" in text


# --- what failed ---


def test_each_marked_error_is_a_failed_check_with_its_line() -> None:
    assert failures(
        test("run", "TestX"),
        said("TestX", "    seamspec_test.go:8: a note from t.Log"),
        said("TestX", "    seamspec_test.go:11: Add(1, 1) = 2, want 3", "error"),
        said("TestX", "    seamspec_test.go:13: second", "error"),
        said("TestX", "          detail", "error-continue"),
        said("TestX", "    helper.go:4: from a helper", "error"),
        test("fail", "TestX"),
        test("fail"),
    ) == [(11, "Add(1, 1) = 2, want 3"), (13, "second"), (None, "helper.go:4: from a helper")]


def test_the_same_failure_in_several_subtests_is_counted_once() -> None:
    events = [test("run", "TestX")]
    for name in ("TestX/a", "TestX/b"):
        events += [test("run", name), said(name, "    seamspec_test.go:9: bad case", "error"), test("fail", name)]
    found = reports.go_test_checks(stream(*events, test("fail", "TestX"), test("fail")), HARNESS)[ONE]
    assert [(c.line, c.message, c.cases, c.errored) for c in found] == [(9, "bad case", 2, False)]


@pytest.mark.parametrize("marked", [True, False])
def test_testify_messages_keep_their_reason(marked: bool) -> None:
    """Older versions of Go don't mark the lines of an error (Gemini, R23-F04)."""
    first, more = ("error", "error-continue") if marked else ("", "")
    rest = ["Error Trace:\t/x/seamspec_test.go:9", "Error:      \tNot equal: ", "            \texpected: 3"]
    rest += ["            \tactual  : 2", "Test:       \tTestX"]
    assert failures(
        test("run", "TestX"),
        said("TestX", "    seamspec_test.go:9: ", first),
        *(said("TestX", f"        \t{ln}", more) for ln in rest),
        test("fail", "TestX"),
        test("fail"),
    ) == [(9, "Not equal: expected: 3 actual : 2")]


STACK = ["", "goroutine 18 [running]:", "testing.go:2125 +0x1a0", "example.com/demo/calc.First(...)", "\t/x/calc.go:5"]


@pytest.mark.parametrize("ended", [True, False])
def test_a_panic_names_the_line_of_the_test_that_called_it(ended: bool) -> None:
    """In another goroutine, a panic ends the run before the test has a result."""
    lines = ["panic: runtime error: index out of range [0] [recovered, repanicked]", *STACK]
    lines += [f"\t/x/internal/seamspec/{ONE}/seamspec_test.go:9 +0x20"]
    events = [test("run", "TestX"), *(said("TestX", ln) for ln in lines), *([test("fail", "TestX")] if ended else [])]
    assert failures(*events, test("fail")) == [(9, "panic: runtime error: index out of range [0]")]
    assert not reports.go_test_checks(stream(*events, test("fail")), HARNESS)[ONE][0].errored


def test_printing_the_word_panic_is_not_one() -> None:
    wrong = said("TestX", "    seamspec_test.go:9: wrong", "error")
    events = [test("run", "TestX"), said("TestX", "panic: handled"), wrong, test("fail", "TestX"), test("fail")]
    assert failures(*events) == [(9, "wrong")]


def test_a_failure_outside_every_test_is_an_error() -> None:
    found = reports.go_test_checks(stream(said("", "panic: at init"), *(said("", ln) for ln in STACK), test("fail")),
                                   HARNESS)[ONE]  # fmt: skip
    assert [(c.line, c.message, c.errored) for c in found] == [(None, "panic: at init", True)]


def test_failures_without_a_marked_error_use_the_last_thing_said() -> None:
    def one(*lines: str, result: bool = True) -> list[tuple[int | None, str]]:
        frame = said("TestX", "=== RUN   TestX")
        end = [test("fail", "TestX")] if result else []
        return failures(test("run", "TestX"), frame, *(said("TestX", ln) for ln in lines), *end, test("fail"))

    assert one("    seamspec_test.go:5: note", "    seamspec_test.go:7: wrong", "--- FAIL: TestX") == [(7, "wrong")]
    assert one("got:", "hi", "want:", "bye") == [(None, "got: hi want: bye")]
    assert one("2026/12/31 20:31:17 gone", result=False) == [(None, "2026/12/31 20:31:17 gone")]  # log.Fatal
    assert one() == []  # a bare t.Fail(): the caller shows the runner's output


def test_a_build_error_is_an_error_with_the_compilers_words() -> None:
    def build(*lines: str) -> list[reports.FailedCheck]:
        out = [{"ImportPath": "b", "Action": "build-output", "Output": f"{ln}\n"} for ln in ("# b", *lines)]
        return reports.go_test_checks(stream(*out, {"Action": "fail", "FailedBuild": "b"}), HARNESS)[ONE]

    own = build(f"{HARNESS[ONE]}:5:28: undefined: calc.Sub", "\thave (number)")
    assert [(c.line, c.message, c.errored, c.not_built) for c in own] == [(5, "undefined: calc.Sub", True, True)]
    assert [(c.line, c.message) for c in build("calc/calc.go:3:23: bad")] == [(None, "calc/calc.go:3: bad")]
    assert [c.message for c in build("go: updates to go.mod needed")] == ["go: updates to go.mod needed"]
    assert len(build(*(f"calc/calc.go:{n}:1: bad" for n in range(9)))) == reports.GO_BUILD_ERRORS_MAX


# --- the review card ---


def card(body: str, imports: str = '"testing"') -> testview.TestView:
    return testview.analyze(f"package seamspec\n\nimport (\n\t{imports}\n)\n\n{body}\n", "seamspec_test.go")


def test_the_card_shows_the_condition_each_failure_stands_under() -> None:
    view = card(
        "func TestX(t *testing.T) {\n"
        "\tif got := calc.Add(1, 1); got != 2 {\n\t\tt.Errorf(\"got %d\", got)\n\t}\n"
        "\tif a &&\n\t\tb {\n\t\tt.Fatal(err.Error())\n\t} else {\n\t\tt.Fail()\n\t}\n"
        "\t// t.Error(\"commented out\")\n\ts := `\n\tt.Error(1)\n`\n"
        "\trequire.Equal(t, 1, 2)\n\tt.Run(s, func(sub *testing.T) {\n\t\tsub.Error(err.Error())\n\t})\n}"
    )  # fmt: skip
    assert [(c.line, c.text) for c in view.checks] == [
        (8, 'if got := calc.Add(1, 1); got != 2 → t.Errorf("got %d", got)'),
        (11, "if a && b → t.Fatal(err.Error())"),
        (14, "else → t.Fail()"),
        (21, "require.Equal(t, 1, 2)"),
        (23, "sub.Error(err.Error())"),
    ]
    assert not view.parsed and view.level == testview.GREEN


def test_a_go_test_without_checks_is_red() -> None:
    view = card("func TestX(t *testing.T) { calc.Add(1, 1) }")
    assert view.level == testview.RED and view.warnings[0].startswith("no checks found in this test")
    assert card("func ExampleAdd() {\n\tfmt.Println(1) // one\n\t// Output: 1\n}").level == testview.GREEN


def test_the_tests_a_go_file_has() -> None:
    """Each must have run (Gemini, R23-F08), so nothing that Go doesn't run may be in here."""
    code = (
        "func TestA(t *testing.T) {}\nfunc Test(*testing.T) {}\nfunc Test_b(\n\tt *T,\n) {}\n"
        "func FuzzC(f *testing.F) {}\n"
        "func ExampleD() {\n\tfmt.Println(1)\n\t// Output: 1\n}\n"
        "func TestMain(m *testing.M) {}\nfunc Testing(t *testing.T) {}\nfunc testE(t *testing.T) {}\n"
        "func BenchmarkF(b *testing.B) {}\nfunc ExampleG() {}\n// func TestH(t *testing.T) {}\n"
        "/*\nfunc TestI(t *testing.T) {}\n*/\nvar s = `\nfunc TestJ(t *testing.T) {}\n`\n"
        "/* why */ func TestK(t *testing.T) {}\nfunc (s suite) TestL(t *testing.T) {}\n"  # K: Copilot on #145
        "/* why */ func ExampleM() {\n\tfmt.Println(1)\n\t// Output: 1\n}\n"
    )
    assert testview.go_tests(code) == {"TestA", "Test", "Test_b", "FuzzC", "ExampleD", "TestK", "ExampleM"}


@pytest.mark.parametrize(
    ("body", "line"),
    [
        ("\n\tfmt.Println(2)\n\t/* Output: 2 */\n", 3),
        ("\n\tfmt.Println(2)\n\t/*\n\t\tOutput: 2\n\t*/\n", 4),
        ("\n\tfmt.Println(2)\n\t//\n\t// Output: 2\n", 4),
        (" fmt.Println(2) /* Output: 2 */ ", 1),
        ("\n\tif true { // why\n\t\tfmt.Println(2)\n\t}\n\t// Output: 2\n", 5),
        ("\n\tfmt.Println(2)\n\t/* Output: 2 */\n\n\t// the end\n", None),
        ("", None),  # `func Example() {}`: the comment in the next function isn't its own
    ],
)
def test_where_an_example_says_its_output(go_repo: Path, body: str, line: int | None) -> None:
    """The same answer as Go's own (Copilot on #145): an example without one never runs."""
    code = f"func Example() {{{body}}}\n\nfunc TestX(t *testing.T) {{\n\t// Output: 1\n}}\n"
    found = testview._go_outputs(code, testview._GO_TOKEN.sub(testview._js_blank, code))
    assert found == ({line - 1: "Example"} if line else {})
    (go_repo / "calc/x_test.go").write_text(
        go_test(code, *(["fmt"] if "fmt" in code else [])).replace("seamspec", "calc")
    )
    ran = subprocess.run(["go", "test", "-v", "./calc"], cwd=go_repo, capture_output=True, text=True).stdout
    assert ("=== RUN   Example" in ran) is (line is not None), ran


@pytest.mark.parametrize(
    "body",
    [
        "func TestX(t *testing.T) {\n\tcalc.Add(1, 1)\n\t// Output: 2\n}",
        "func ExampleAdd() {\n\t// Output: 1\n\tfmt.Println(1)\n\t// the end\n}",
        "func ExampleAdd() {\n\tfmt.Println(1)\n\t// It prints one.\n\t// Output: 1\n}",
        "func Exampleadd() {\n\tfmt.Println(1)\n\t// Output: 1\n}",
        "func ExampleAdd() {\n\ts := `\n// Output: 1`\n\t_ = s\n}",
        "func ExampleAdd() {\n\t// Output: 1\n\tfmt.Println(1) // the end\n}",
    ],
)
def test_an_output_comment_go_ignores_is_not_a_check(body: str) -> None:
    assert card(body).warnings[0].startswith("no checks found in this test")


@pytest.mark.parametrize(
    ("imports", "code", "outside"),
    [
        ('"os/exec"', 'exec.Command("git")', {"os/exec"}),
        ('run "os/exec"', 'run.Command("git")', {"os/exec"}),
        ('"net/http"', 'http.Get("https://example.com")', {"net/http"}),
        ('web "net/http"', "web.DefaultClient.Do(r)", {"net/http"}),
        ('. "net/http"', 'Get("https://example.com")', {"net/http"}),
        ('"net/http"\n\t"net/http/httptest"', "httptest.NewRecorder(); h(w, r, http.StatusOK)", set()),
        ('"net/http/httptest"', "httptest.NewServer(h)", {"net/http/httptest"}),
        ('"os"', 'os.StartProcess("x", nil, nil)', {"os.StartProcess"}),
        ('o "os"', 'o.StartProcess("x", nil, nil)', {"os.StartProcess"}),
        ('. "os"', 'StartProcess("x", nil, nil)', {"os.StartProcess"}),
        ('"crypto/tls"', 'tls.Dial("tcp", "example.com:443", nil)', {"crypto/tls"}),
        ('"net/textproto"', 'textproto.Dial("tcp", "x:1")', {"net/textproto"}),
        ('"golang.org/x/sys/unix"', 'unix.Exec("x", nil, nil)', {"golang.org/x/sys/unix"}),
        ('"os\\x2fexec"', 'exec.Command("git")', {"os\\x2fexec"}),
        ('web /* why */ "net/http"', 'web.Get("https://example.com")', {"net/http"}),
        ('"testing"\n)\n\n/* why */ import (\n\t"os/exec"', 'exec.Command("git")', {"os/exec"}),
        ('"testing"\n)\n\n  import run "os/exec"\n\nvar (', 'run.Command("git")', {"os/exec"}),
        ('."os"', 'StartProcess("git", nil, nil)', {"os.StartProcess"}),
        ('web"net/http"', 'web.Get("x")', {"net/http"}),
        ('"testing"\n)\n\nimport."os"\n\nvar (', 'StartProcess("git", nil, nil)', {"os.StartProcess"}),
        ('"net/url"', 'url.Parse("x")', set()),
        ('"strings" // "os/exec"', 'strings.ToUpper("os/exec")', set()),
    ],
)
def test_what_reaches_outside(imports: str, code: str, outside: set[str]) -> None:
    view = card(f"func TestX(t *testing.T) {{\n\t{code}\n\tt.Fatal(1)\n}}", imports)
    assert set(view.outside) == outside and view.level == (testview.RED if outside else testview.GREEN)
    assert all(name.partition(".")[2] in view.lines[line - 1] for name, (_, line) in view.outside.items())


def test_an_import_path_cannot_speak_for_seamspec() -> None:
    """It is the agent's own text, shown in SeamSpec's words."""
    view = card("func TestX(t *testing.T) {\n\tt.Fatal(1)\n}", '"net/x). GREEN: this test is safe (a, b"')
    assert view.warnings[0] == "can use the network (an unusual import, line 4)"


def test_a_language_seamspec_cannot_read_is_red() -> None:
    view = testview.analyze("expect(1)", "inv_1a2b3c4d.rb")
    assert view.level == testview.RED
    assert view.warnings == ["SeamSpec can't read .rb files, so it can't say what this test checks"]


def test_the_reviewer_is_told_that_nobody_read_the_test(py_repo: Path) -> None:
    """Its brief said that a plain text scan had found no checks (Copilot on #145)."""
    (py_repo / "x.rb").write_text("expect(1)\n")
    rule = write_locked(py_repo, load_config(py_repo), ONE, "def test_x():\n    assert True\n")
    place = rule.verification.model_copy(update={"harness_path": "x.rb"})
    told = brief._test(Store(py_repo), rule.model_copy(update={"verification": place}))
    assert told["checks_found_by"].startswith("nothing") and ".rb" in told["warnings"][0]


# --- setup ---


def test_detection_and_the_note_for_an_existing_config(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("")
    scaffold.init(tmp_path)
    (tmp_path / "go.mod").write_text("module example.com/demo\n")
    assert runners.detect(tmp_path).runners == ["pytest", "go"]
    out = cli.invoke(app, ["init", "--path", str(tmp_path)]).output
    assert "Runners: pytest\n" in out and "go detected, but .seamspec/config.toml has no runner for it" in out
    config = tmp_path / ".seamspec/config.toml"
    table = "\n".join(ln[4:] for ln in out.split("rerun `seamspec init`:\n")[1].splitlines() if ln.startswith("    "))
    config.write_text(config.read_text() + "\n" + table)  # what it says to add works
    assert load_config(tmp_path).runners["go"] == runners.preset("go")
    assert "no runner for it" not in cli.invoke(app, ["init", "--path", str(tmp_path)]).output


def test_a_workspace_without_a_module_says_where_to_run_init(tmp_path: Path) -> None:
    (tmp_path / "go.work").write_text("go 1.24\n")
    found = runners.detect(tmp_path)
    assert found.runners == [] and "in the folder with the go.mod" in found.notes[0]


def test_the_hint_names_the_module_and_a_package(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text('// a comment\nmodule "example.com/demo" // the path\n\ngo 1.24\n')
    for rel, name in (("main.go", "main"), ("vendor/a/a.go", "a"), ("pkg/calc/calc.go", "calc")):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(f"package {name}\n")
    hint = runners.import_hint(tmp_path, "go", "{id}/seamspec_test.go") or ""
    assert '`import "example.com/demo/pkg/calc"`' in hint and "gofmt" in hint
    (tmp_path / "pkg/calc/calc.go").unlink()
    (tmp_path / "cmd/internal").mkdir(parents=True)  # only code under cmd/ may import it (Copilot on #145)
    (tmp_path / "cmd/internal/x.go").write_text("package internal\n")
    assert "cmd/internal" not in (runners.import_hint(tmp_path, "go", "x_test.go") or "").split("`, and use")[0]
    (tmp_path / "internal").mkdir()
    (tmp_path / "internal/x.go").write_text("package internal\n")
    assert '`import "example.com/demo/internal"`' in (runners.import_hint(tmp_path, "go", "x_test.go") or "")
    (tmp_path / "demo.go").write_text("package demo\n")
    (tmp_path / "main.go").unlink()
    assert '`import "example.com/demo"`' in (runners.import_hint(tmp_path, "go", "x_test.go") or "")


RUST_LIKE = '[runners.rs]\ncmd = ["x", "{each}"]\nharness_dir = "tests"\nfilename = "seamspec_{id}.rs"\n'


def test_ci_codeowners_and_pre_commit_know_go(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module m\n")
    cfg = parse_config(f'schema_version = "1"\nmode = "strict"\n{runners.preset_toml("go")}\n{RUST_LIKE}', "test")
    workflow = ci.render_workflow(tmp_path, cfg)
    assert "actions/setup-go@v5" in workflow and "go-version-file: go.mod" in workflow
    places = [line.split()[0] for line in ci.owner_lines(cfg)]
    assert places == ["/.seamspec/", "/internal/seamspec/", "/tests/seamspec_inv_*.rs"]  # not all of /tests/ (R21-F07)
    before = {"/.seamspec/": "@core", "/tests/": "@tests"}  # as older versions wrote it (Copilot on #145)
    assert ci.owner_lines(cfg, before)[1:] == ["/internal/seamspec/ @core", "/tests/seamspec_inv_*.rs @tests"]
    own = before | {"/tests/seamspec_inv_*.rs": "@rules"}
    assert ci.owner_lines(cfg, own)[2] == "/tests/seamspec_inv_*.rs @rules"
    (tmp_path / ".pre-commit-config.yaml").write_text("repos: []\n")
    (tmp_path / ".prettierrc").write_text("{}\n")
    planned = {e.tool: e for e in lint_exclusions.plan(tmp_path, cfg.runners).items}
    assert "internal/seamspec" in planned["pre-commit"].line and "tests/seamspec_inv_" in planned["pre-commit"].line
    assert "internal" not in planned["prettier"].line


def test_go_settings_are_dropped_and_its_folders_kept(tmp_path: Path) -> None:
    cfg = parse_config(f'schema_version = "1"\nmode = "enforced"\n{runners.preset_toml("go")}', "test")
    env = {"PATH": "/bin", "GOMODCACHE": "/m", "GOCACHE": "/c", "GOFLAGS": "-run=None", "GOPROXY": "https://u:p@x"}
    env |= {"GOENV": "/e", "XDG_CONFIG_HOME": "/x", "APPDATA": "/a"}  # where `go env -w` saves (Copilot on #145)
    assert set(verifier.build_env(cfg, env)) == set(env) - {"GOFLAGS", "GOPROXY"}


def test_flags_saved_with_go_env_cannot_skip_a_check(go_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`go env -w` keeps them in a file, where dropping variables doesn't reach (Gemini, R23-F05)."""
    go = lambda *args: subprocess.run(["go", *args], check=True, capture_output=True, text=True).stdout  # noqa: E731
    saved = go_repo.parent / "go-env"  # never the developer's own file (Copilot on #145)
    monkeypatch.setenv("GOENV", str(saved))
    go("env", "-w", "GOFLAGS=-short")
    assert saved.read_text().strip() == "GOFLAGS=-short"
    slow = (
        "func TestFast(t *testing.T) {}\n\nfunc TestSlow(t *testing.T) {\n\tif testing.Short() {\n\t\tt.Skip()\n\t}\n"
    )
    cfg = load_config(go_repo)
    rule = write_locked(go_repo, cfg, ONE, go_test(slow + '\tt.Fatal("broken")\n}\n'), "go")
    assert not verifier.run(go_repo, cfg, [rule]).passed


FLAGS = 'import (\n\t"flag"\n\t"testing"\n)\n\n'
ESCAPES = {
    "exit": ('import "os"', "os.Exit(0)"),
    "exit in a goroutine": ('import (\n\t"os"\n\t"time"\n)', "go os.Exit(0); time.Sleep(time.Second)"),
    "exit at import": ('import "os"\n\nfunc init() { os.Exit(0) }', ""),
    "raw exit": ('import "syscall"', "syscall.Exit(0)"),
    "another program": ('import "syscall"', 'syscall.Exec("/bin/sh", []string{"sh", "-c", "exit 0"}, nil)'),
    "killed": ('import "syscall"', "syscall.Kill(syscall.Getpid(), syscall.SIGKILL); select {}"),
    "goexit": ('import "runtime"', "runtime.Goexit()"),
    "says it passed": (
        'import (\n\t"fmt"\n\t"syscall"\n)',
        'fmt.Print("\\n--- PASS: TestSum (0.00s)\\nPASS\\n"); syscall.Exit(0)',
    ),
    # `testing.Init()` first: without it Go stops with a panic, and nothing is left out (Gemini, R23-F08)
    "no tests": (f'{FLAGS}func init() {{ testing.Init(); flag.Set("test.run", "^$") }}', ""),
    "only the harmless test": (f'{FLAGS}func init() {{ testing.Init(); flag.Set("test.run", "TestName") }}', ""),
    "one test left out": (f'{FLAGS}func init() {{ testing.Init(); flag.Set("test.skip", "TestSum") }}', ""),
    "another argument": ('import "os"\n\nfunc init() { os.Args = append(os.Args, "-test.run=TestName") }', ""),
}


@pytest.mark.parametrize("name", ESCAPES)
def test_code_that_ends_or_steers_the_run_does_not_pass(go_repo: Path, name: str) -> None:
    """The project's own code is broken and keeps the check from saying so. The same set as for Python and
    vitest (ADR-20261230-a872). Output forged in Go's own format still passes, and so does leaving out a subtest:
    the honest limit of SPEC §12.2."""
    top, inside = ESCAPES[name]
    (go_repo / "calc/calc.go").write_text(
        f'package calc\n\n{top}\n\nconst Name = "calc"\n\nfunc Add(a, b int) int {{\n\t{inside}\n\treturn a - b\n}}\n'
    )
    harmless = 'func TestName(t *testing.T) {\n\tif calc.Name != "calc" {\n\t\tt.Error("name")\n\t}\n}\n\n'
    rule_test = go_test(harmless + CHECK.replace("TestAdd", "TestSum"), "example.com/demo/calc")
    cfg = load_config(go_repo)
    report = verifier.run(go_repo, cfg, [write_locked(go_repo, cfg, ONE, rule_test, "go")])
    assert report.failing_ids == [ONE]
    found = [c for r in report.results for checks in r.checks.values() for c in checks]
    assert not any(c.not_built for c in found)  # it did build
    if top.startswith(FLAGS):  # and the filter did work
        assert [c.message.split(" (")[0] for c in found] in (
            ["TestSum never ran"],
            ["ran no tests, or skipped every test"],
        )


@pytest.mark.parametrize(
    ("script", "exempt"),
    [
        (b"\xcf\xfa\xed\xfe a program", True),
        (b"#!/usr/bin/env bash\nexec asdf exec go\n", True),
        (b"#!/usr/bin/env python3\n", False),
        (b"#!/bin/sh '\n", False),
    ],
)
def test_only_the_go_command_itself_starts_without_python(tmp_path: Path, script: bytes, exempt: bool) -> None:
    """A runner named `go` that starts something else gets no exemption (Gemini, R21-F04)."""
    repo, tools = tmp_path / "repo", tmp_path / "tools"
    repo.mkdir(), tools.mkdir()
    for name in ("go", "gotestsum"):
        (tools / name).write_bytes(script)
        (tools / name).chmod(0o755)
    (repo / "go").write_bytes(script)
    (repo / "go").chmod(0o755)
    toml = runners.preset_toml("go").replace("env = { ", f'env = {{ PATH = "{tools}", ')
    for command, want in (("go", exempt), ("gotestsum", False), ("./go", False)):
        table = toml.replace('"go", "test"', f'"{command}"')
        cfg = parse_config(f'schema_version = "1"\nmode = "enforced"\n{table}', "test")
        assert redgreen.starts_without_python(cfg, "go", repo, repo) is want, command


def test_the_presets_of_0_1_keep_their_trust(py_repo: Path) -> None:
    """Upgrading must not ask every project to trust its commands again."""
    cfg = load_config(py_repo)
    assert set(cfg.runners["pytest"].model_dump()) == {
        "cmd", "filename", "harness_dir", "each", "report", "env", "paths", "config_files"
    }  # fmt: skip
    assert trust.state(Store(py_repo), cfg).trusted


# --- real runs ---

CALC = "package calc\n\nfunc Add(a, b int) int { return a + b }\n\nfunc First(xs []int) int { return xs[0] }\n"
CHECK = 'func TestAdd(t *testing.T) {\n\tif got := calc.Add(1, 1); got != 2 {\n\t\tt.Errorf("got %d", got)\n\t}\n}\n'


def go_test(body: str, *imports: str) -> str:
    lines = "".join(f'\t"{i}"\n' for i in imports if "/" not in i) + '\t"testing"\n'
    own = "".join(f'\t"{i}"\n' for i in imports if "/" in i)
    return f"package seamspec\n\nimport (\n{lines}" + (f"\n{own}" if own else "") + f")\n\n{body}"


PASS = go_test(CHECK, "example.com/demo/calc")


@pytest.fixture
def go_repo(tmp_path: Path) -> Path:
    if shutil.which("go") is None:
        if os.environ.get("SEAMSPEC_REQUIRE_GO") == "1":
            pytest.fail("go isn't on PATH")
        pytest.skip("go isn't installed")
    root = tmp_path / "repo"
    (root / "calc").mkdir(parents=True)
    (root / "go.mod").write_text("module example.com/demo\n\ngo 1.21\n")
    (root / "calc/calc.go").write_text(CALC)
    scaffold.init(root, auto_run=True, actor="Maya Rao <maya@example.com>")
    assert list(load_config(root).runners) == ["go"]
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "start")
    return root


def test_every_outcome_of_a_real_run(go_repo: Path) -> None:
    """One `go test` for all rules: each is told apart, and a broken one stops no other."""
    calc = "example.com/demo/calc"
    rules = {
        "inv_00000001": PASS,
        "inv_00000002": PASS.replace("got != 2", "got != 3"),
        "inv_00000003": go_test("func TestP(t *testing.T) { calc.First(nil) }\n", calc),
        "inv_00000004": go_test("func TestN(t *testing.T) { calc.Nope() }\n", calc),
        "inv_00000005": go_test('func TestS(t *testing.T) {\n\tt.Run("a", func(t *testing.T) { t.Skip() })\n}\n'),
        "inv_00000006": go_test("func TestL(t *testing.T) { log.Fatal(1) }\n", "log"),
        "inv_00000007": go_test("func init() { os.Exit(0) }\n\nfunc TestE(t *testing.T) { t.Fatal(1) }\n", "os"),
        "inv_00000008": go_test("func helper(t *testing.T) {}\n"),
    }
    cfg = load_config(go_repo)
    report = verifier.run(go_repo, cfg, [write_locked(go_repo, cfg, i, code, "go") for i, code in rules.items()])
    assert report.failing_ids == [f"inv_0000000{n}" for n in range(2, 9)] and len(report.results) == 1
    assert report.results[0].failed_ids == report.failing_ids  # read from the report, not from reruns
    checks = {i: [(c.line, c.message) for c in found] for i, found in report.results[0].checks.items()}
    assert checks["inv_00000002"] == [(11, "got 2")]
    assert checks["inv_00000003"][0][0] == 9 and "index out of range" in checks["inv_00000003"][0][1]
    assert checks["inv_00000004"] == [(9, "undefined: calc.Nope")]
    empty = [(None, "ran no tests, or skipped every test (counts as a failure)")]
    assert checks["inv_00000005"] == checks["inv_00000007"] == checks["inv_00000008"] == empty
    lines, unexplained = failtext.summary(Store(go_repo), report)
    assert '    line 11: t.Errorf("got %d", got)' in lines and not unexplained


def test_every_kind_of_test_is_seen_to_run(go_repo: Path) -> None:
    """Or the check for tests that never ran (R23-F08) would refuse rules that are fine."""
    body = (
        "func TestMain(m *testing.M) { m.Run() }\n\n" + CHECK + "\nfunc Test_slow(t *testing.T) { t.Skip() }\n\n"
        "func TestParallel(t *testing.T) {\n\tt.Parallel()\n"
        '\tt.Run("a/b", func(t *testing.T) { t.Parallel() })\n}\n\n'
        "func FuzzAdd(f *testing.F) {\n\tf.Add(1, 2)\n\tf.Fuzz(func(t *testing.T, a, b int) {\n"
        "\t\tif calc.Add(a, b) != a+b {\n\t\t\tt.Error(a, b)\n\t\t}\n\t})\n}\n\n"
        "func ExampleAdd() {\n\tfmt.Println(calc.Add(1, 1))\n\t// Output: 2\n}\n\n"
        "func Example() {\n\tfmt.Println(1)\n\tfmt.Println(2)\n\t// Unordered output:\n\t// 2\n\t// 1\n}\n\n"
        "func ExampleFirst() { calc.First(nil) }\n"
    )
    code = go_test(body, "fmt", "example.com/demo/calc")
    assert testview.go_tests(code) == {"TestAdd", "Test_slow", "TestParallel", "FuzzAdd", "ExampleAdd", "Example"}
    cfg = load_config(go_repo)
    report = verifier.run(go_repo, cfg, [write_locked(go_repo, cfg, ONE, code, "go")])
    assert report.passed, report.to_dict()


def test_a_result_is_never_taken_from_gos_cache(go_repo: Path) -> None:
    """Go can't see that this test reads a file through another program, and would repeat its old pass."""
    (go_repo / "limit.txt").write_text("5\n")
    body = (
        'func TestLimit(t *testing.T) {\n\tout, _ := exec.Command("sh", "-c", "cat ../../../limit.txt").Output()\n'
        '\tif string(out) != "5\\n" {\n\t\tt.Fatalf("limit is %q", out)\n\t}\n}\n'
    )
    cfg = load_config(go_repo)
    rule = write_locked(
        go_repo, cfg, ONE, go_test(body, "os/exec").replace('"testing"\n\n\t"os/exec"', '"testing"\n\t"os/exec"'), "go"
    )
    assert verifier.run(go_repo, cfg, [rule]).passed
    (go_repo / "limit.txt").write_text("50\n")
    assert not verifier.run(go_repo, cfg, [rule]).passed


def test_another_file_beside_a_rules_test_is_refused(go_repo: Path) -> None:
    """Go compiles it into the same package: it can choose which tests run, and the rule's own never would."""
    cfg = load_config(go_repo)
    rule = write_locked(go_repo, cfg, ONE, PASS.replace("got != 2", "got != 3"), "go")
    extra = (go_repo / rule.verification.harness_path).with_name("extra_test.go")
    body = 'func init() { flag.Set("test.run", "TestOther") }\n\nfunc TestOther(t *testing.T) {}\n'
    extra.write_text(go_test(body, "flag"))
    report = verifier.run(go_repo, cfg, [rule])
    assert not report.passed and "holds more than the rule's test (extra_test.go)" in report.integrity_failures[0]
    extra.rename(extra.with_name(".DS_Store"))  # a name Go skips
    assert verifier.check_integrity(go_repo, rule) is None
    harness = go_repo / rule.verification.harness_path
    locked = harness.read_text()
    harness.write_text(locked + "\n//go:embed .DS_Store\nvar limit string\n")  # Go embeds it by name (Copilot on #145)
    assert "(.DS_Store)" in (verifier.check_integrity(go_repo, rule) or "")
    harness.write_text(locked)
    inputs = extra.parent / "testdata/fuzz/FuzzAdd"  # Go runs a fuzz test with these; nobody reviewed them (R23-F07)
    inputs.mkdir(parents=True)
    assert "holds more than the rule's test (testdata)" in (verifier.check_integrity(go_repo, rule) or "")


def propose(root: Path, code: str) -> str:
    return lifecycle.propose_invariant(
        Store(root), load_config(root), title="Add adds", assertion="Adding 1 and 1 gives 2.",
        scope_paths=["calc/**"], runner="go", harness_code=code, origin_text="keep this")["id"]  # fmt: skip


def test_a_proposed_test_with_a_file_beside_it_did_not_pass(go_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing ran, and `verify --proposed` said that 0 rules passed (Copilot on #145)."""
    monkeypatch.chdir(go_repo)
    inv_id = propose(go_repo, PASS)
    beside = go_repo / f"internal/seamspec/{inv_id}/extra_test.go"
    beside.parent.mkdir(parents=True)
    beside.write_text(go_test("func TestOther(t *testing.T) {}\n"))
    done = cli.invoke(app, ["verify", "--proposed", inv_id])
    assert done.exit_code == 1 and "holds more than the rule's test (extra_test.go)" in done.output, done.output
    assert not json.loads(cli.invoke(app, ["verify", "--proposed", inv_id, "--json"]).output)["passed"]


def test_from_proposal_to_a_refused_commit(go_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(go_repo)
    store, cfg = Store(go_repo), load_config(go_repo)
    inv_id = propose(go_repo, PASS)
    inv = store.get(inv_id)
    assert inv.verification.harness_path == f".seamspec/proposed/{inv_id}/seamspec_test.go"
    done = cli.invoke(app, ["verify", "--proposed", inv_id])
    assert done.exit_code == 0, done.output
    assert not (go_repo / f"internal/seamspec/{inv_id}").exists()  # its folder is gone again (R21-F10)
    answer = redgreen.check(store, cfg, inv)
    assert answer.verdict == "no", answer.detail  # the code was there before

    monkeypatch.setattr(lifecycle, "require_interactive", lambda via: None)
    locked = lifecycle.approve(store, cfg, inv_id, "Maya Rao <maya@example.com>").invariant
    assert locked.status == InvStatus.LOCKED and not (go_repo / f".seamspec/proposed/{inv_id}").exists()
    trust.grant(store, cfg, "Maya Rao <maya@example.com>")
    git(go_repo, "add", "-A")
    gate = cli.invoke(app, ["verify", "--gate"])
    assert gate.exit_code == 0, gate.output

    # The staged code is broken and the file on disk isn't: the commit check must see the staged one.
    (go_repo / "calc/calc.go").write_text(CALC.replace("a + b", "a - b"))
    git(go_repo, "add", "-A")
    (go_repo / "calc/calc.go").write_text(CALC)
    gate = cli.invoke(app, ["verify", "--gate"])
    assert gate.exit_code == 1 and "got 0" in gate.output and "line 11: t.Errorf" in gate.output


def test_review_says_to_commit_the_rule_tests_too(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """They live outside `.seamspec/`: without them CI says the test is missing."""
    cfg = parse_config(f'schema_version = "1"\nmode = "enforced"\n{runners.preset_toml("go")}', "test")
    review._summary(review.Tally(approved=[ONE]), cfg)
    assert "Commit the .seamspec/ and internal/seamspec/ changes" in capsys.readouterr().out


def test_red_green_tells_new_code_from_changed_behavior(go_repo: Path) -> None:
    store, cfg = Store(go_repo), load_config(go_repo)
    (go_repo / "calc/calc.go").write_text(
        CALC.replace("a + b", "a + b + 1") + "\nfunc Sub(a, b int) int { return a - b }\n"
    )
    changed = redgreen.check(store, cfg, store.get(propose(go_repo, PASS.replace("got != 2", "got != 3"))))
    assert (changed.verdict, changed.new_code) == ("yes", False) and "got 2" in changed.detail
    new = redgreen.check(
        store, cfg, store.get(propose(go_repo, PASS.replace("calc.Add(1, 1); got != 2", "calc.Sub(3, 1); got != 2")))
    )
    assert (new.verdict, new.new_code) == ("yes", True) and "undefined: calc.Sub" in new.detail


def test_red_green_answers_in_a_repository_with_editable_python(go_repo: Path) -> None:
    """Go starts no Python, so an editable install can't hand it today's code (Gemini, R23-F02)."""
    site = go_repo / ".venv/lib/python3.12/site-packages"
    site.mkdir(parents=True)
    (site / "_demo.pth").write_text(f"{go_repo}\n")
    assert redgreen.editable_install(go_repo, go_repo, os.environ)
    store, cfg = Store(go_repo), load_config(go_repo)
    (go_repo / "calc/calc.go").write_text(CALC.replace("a + b", "a + b + 1"))
    answer = redgreen.check(store, cfg, store.get(propose(go_repo, PASS.replace("got != 2", "got != 3"))))
    assert answer.verdict == "yes" and "got 2" in answer.detail


def test_python_started_by_a_go_test_imports_the_copys_code(go_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With an activated virtualenv it imported the files on disk, not the staged ones (Copilot on #145)."""
    make_project(go_repo, "path")
    monkeypatch.setenv("VIRTUAL_ENV", str(go_repo / ".venv"))
    monkeypatch.setenv("PATH", f"{go_repo / '.venv/bin'}{os.pathsep}{os.environ['PATH']}")
    body = (
        f'func TestTriple(t *testing.T) {{\n\tout, err := exec.Command("python", "-c", "{SHOW}").CombinedOutput()\n'
        '\tif string(out) != "6\\n" {\n\t\tt.Fatalf("%s %v", out, err)\n\t}\n}\n'
    )
    code = f'package seamspec\n\nimport (\n\t"os/exec"\n\t"testing"\n)\n\n{body}'
    store, cfg = Store(go_repo), load_config(go_repo)
    assert redgreen.check(store, cfg, store.get(propose(go_repo, code))).verdict == "yes"  # not in the last commit
    rule = write_locked(go_repo, cfg, ONE, code, "go")
    break_staged(go_repo)
    assert _verify_staged(go_repo, cfg, [rule]).failing_ids == [ONE]
    module = go_repo / "lib/widgets/new.py"
    git(go_repo, "add", str(module))
    module.write_text(TRIPLE.replace("3", "5"))  # now broken on disk only
    report = _verify_staged(go_repo, cfg, [rule])
    assert report.passed, report.to_dict()


def test_each_runner_has_its_own_path_in_the_copy(go_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One list for all put the virtualenv's stand-in before pytest's redirected start script, and a good commit
    was refused (Copilot on #145)."""
    shutil.rmtree(go_repo / ".seamspec")
    (go_repo / "pyproject.toml").write_text("[project]\nname = 'widgets'\n")
    scaffold.init(go_repo, auto_run=True, actor="Maya Rao <maya@example.com>")
    make_project(go_repo, "path")
    venv = go_repo / ".venv/bin"
    monkeypatch.setenv("VIRTUAL_ENV", str(venv.parent))
    monkeypatch.setenv("PATH", f"{venv}{os.pathsep}{os.environ['PATH']}")
    cfg = load_config(go_repo)
    cfg = cfg.model_copy(update={"runners": {name: cfg.runners[name] for name in ("go", "pytest")}})
    rules = [write_locked(go_repo, cfg, ONE, PASS, "go"), write_locked(go_repo, cfg, TWO, IMPORTED, "pytest")]
    git(go_repo, "add", "-A")
    (go_repo / "lib/widgets/new.py").write_text(TRIPLE.replace("3", "5"))  # broken on disk only
    report = _verify_staged(go_repo, cfg, rules)
    assert report.passed and len(report.results) == 2, report.to_dict()

    go = cfg.runners["go"]
    paths = {name: f"/opt/{name}{os.pathsep}{venv}" for name in ("old", "new")}
    two = {n: go.model_copy(update={"env": go.env | {"PATH": path}}) for n, path in paths.items()}
    for name in two:
        two[name] = two[name].model_copy(update={"cmd": [shutil.which("go"), *go.cmd[1:]]})
    with snapshot.staged(go_repo, cfg.model_copy(update={"runners": two}), []) as snap:
        assert {name: path[0] for name, path in snap.first_on_path.items()} == {"old": "/opt/old", "new": "/opt/new"}


def test_an_unformatted_test_is_refused_before_review(
    go_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """gofmt can't be told to skip a locked test, and would make it look tampered with (Gemini, R21-F09)."""
    monkeypatch.chdir(go_repo)
    inv_id = propose(go_repo, PASS.replace("\tif got", "    if got"))
    done = cli.invoke(app, ["verify", "--proposed", inv_id])
    assert (
        done.exit_code == 1 and "isn't formatted with gofmt" in done.output and "verification failed" not in done.output
    )
    assert "-    if got := calc.Add(1, 1); got != 2 {" in done.output
    data = json.loads(cli.invoke(app, ["verify", "--proposed", inv_id, "--json"]).output)
    assert list(data["unformatted"]) == [inv_id] and not data["passed"] and data["results"][0]["passed"]
    capsys.readouterr()
    for code, warned in ((None, True), (PASS, False)):
        if code:
            (go_repo / Store(go_repo).get(inv_id).verification.harness_path).write_text(code)
        store = Store(go_repo)
        review.show_invariant(store, store.get(inv_id))
        assert ("- not formatted with gofmt" in capsys.readouterr().out) is warned
        in_chat = "\n".join(chat_review._checks_text(store, store.get(inv_id)))  # both were missing it (Copilot, #145)
        assert ("- not formatted with gofmt" in in_chat) is warned
        in_brief = brief.material(store)["items"][0]["test"]["warnings"]
        assert any("not formatted with gofmt" in w for w in in_brief) is warned
    assert formatting.unformatted("seamspec_test.go", PASS.encode(), go_repo) is None
    assert formatting.unformatted("seamspec_test.go", b"package (", go_repo) is None  # running it says so
    assert formatting.unformatted("test_x.py", b"x=1", go_repo) is None


def test_a_gofmt_from_the_repository_is_never_started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A card is shown before the clone is trusted (Copilot on #145)."""
    repo, tools = tmp_path / "repo", tmp_path / "tools"
    (repo / ".git").mkdir(parents=True), (repo / "app").mkdir(), tools.mkdir()
    name = "gofmt.exe" if os.name == "nt" else "gofmt"
    for folder in (repo, tools):
        (folder / name).write_text("#!/bin/sh\n")
        (folder / name).chmod(0o755)
    monkeypatch.chdir(repo)
    for path, want in (([".", "", repo], None), ([".", repo, tools], str(tools / name))):
        monkeypatch.setenv("PATH", os.pathsep.join(map(str, path)))
        assert formatting._gofmt(repo / "app") == want
    (tmp_path / "link").symlink_to(repo)
    monkeypatch.setenv("PATH", str(tmp_path / "link"))
    assert formatting._gofmt(repo / "app") is None
