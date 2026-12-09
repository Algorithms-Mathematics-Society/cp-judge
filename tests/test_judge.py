"""End-to-end judging in a real isolate sandbox, with real compilers."""

from __future__ import annotations

import shutil
from pathlib import Path

import packages
import pytest

from cpjudge import polygon
from cpjudge.judge import Judge, Options

pytestmark = pytest.mark.skipif(shutil.which("isolate") is None, reason="isolate is not installed")

MLE = (
    "#include <vector>\n#include <cstdio>\n"
    'int main(){std::vector<char> v(600<<20, 1); long s=0; for(auto c:v) s+=c; printf("%ld\\n", s);}'
)


@pytest.fixture(scope="module")
def judge(tmp_path_factory: pytest.TempPathFactory) -> Judge:
    return Judge(40, tmp_path_factory.mktemp("cache"))


@pytest.fixture(scope="module")
def pkgs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("pkgs")
    packages.a_plus_b(base)
    packages.guess(base)
    packages.subtasks(base)
    packages.file_io(base)
    return base


def load(base: Path, name: str) -> polygon.Problem:
    return polygon.load(base / name)


@pytest.mark.parametrize(
    ("solution", "language", "verdict"),
    [
        ("main.cpp", "cpp17", "AC"),
        ("main.cpp", "cpp20", "AC"),
        ("wa.cpp", "cpp17", "WA"),
        ("tle.cpp", "cpp17", "TLE"),
        ("ok.py", "python3", "AC"),
        ("ok.py", "pypy3", "AC"),
        ("Sum.java", "java21", "AC"),
    ],
)
def test_icpc_verdicts(
    judge: Judge, pkgs: Path, solution: str, language: str, verdict: str
) -> None:
    problem = load(pkgs, "aplusb")
    source = (pkgs / "aplusb/solutions" / solution).read_text()
    result = judge.judge(problem, "aplusb", source, language)
    assert result.verdict == verdict
    if verdict == "AC":
        assert result.passed_count == result.total_count == 3
        assert result.first_failed_test is None
    else:
        # ICPC stops at the first failure and says which test it was.
        assert result.first_failed_test == 1
        assert len(result.testcases) == 1


def test_compile_error_is_reported(judge: Judge, pkgs: Path) -> None:
    result = judge.judge(load(pkgs, "aplusb"), "aplusb", "int main(){ return x; }", "cpp17")
    assert result.verdict == "CE"
    assert "not declared" in result.compile_output


def test_runtime_failures(judge: Judge, pkgs: Path) -> None:
    problem = load(pkgs, "aplusb")
    assert judge.judge(problem, "aplusb", "int main(){int*p=0;return *p;}", "cpp17").verdict == "RE"
    assert judge.judge(problem, "aplusb", MLE, "cpp17").verdict == "MLE"
    flood = "#include <cstdio>\nint main(){for(;;)putchar('x');}"
    assert judge.judge(problem, "aplusb", flood, "cpp17").verdict == "OLE"
    fork = "#include <unistd.h>\nint main(){for(;;)fork();}"
    assert judge.judge(problem, "aplusb", fork, "cpp17").verdict in ("TLE", "RE")


def test_hidden_tests_never_carry_output(judge: Judge, pkgs: Path) -> None:
    problem = load(pkgs, "aplusb")
    source = (pkgs / "aplusb/solutions/wa.cpp").read_text()
    result = judge.judge(problem, "aplusb", source, "cpp17", Options(run_all_tests=True))
    for test in result.testcases:
        if not test.sample:
            assert test.stdout is None
            assert test.checker_message == ""


def test_samples_run_shows_output(judge: Judge, pkgs: Path) -> None:
    problem = load(pkgs, "aplusb")
    result = judge.judge(
        problem, "aplusb", packages.SOLUTIONS["wa.cpp"], "cpp17", Options(tests="samples")
    )
    assert result.verdict == "WA"
    assert result.total_count == 1
    assert result.testcases[0].stdout.strip() == "-1"
    assert result.testcases[0].checker_message


def test_custom_cases(judge: Judge, pkgs: Path) -> None:
    problem = load(pkgs, "aplusb")
    cases = [
        {"input": "2 3\n"},
        {"input": "2 3\n", "expected": "6\n"},
        {"input": "2 3\n", "expected": "5"},
    ]
    result = judge.judge(
        problem,
        "aplusb",
        packages.SOLUTIONS["ok.py"],
        "python3",
        Options(tests="custom", custom_cases=cases),
    )
    assert [t.verdict for t in result.testcases] == ["", "WA", "AC"]
    assert result.testcases[0].stdout == "5\n"


def test_interactive(judge: Judge, pkgs: Path) -> None:
    problem = load(pkgs, "guess")
    assert problem.interactive
    ok = judge.judge(problem, "guess", packages.GUESS_SOLUTION, "cpp17")
    assert ok.verdict == "AC" and ok.passed_count == 3
    wrong = judge.judge(problem, "guess", packages.GUESS_WRONG, "cpp17")
    assert wrong.verdict == "WA" and wrong.first_failed_test == 1
    assert "secret was 7" in wrong.testcases[0].checker_message  # sample: message shown
    silent = judge.judge(problem, "guess", packages.GUESS_SILENT, "cpp17")
    assert silent.verdict in ("ILE", "TLE")


def test_ioi_groups(judge: Judge, pkgs: Path) -> None:
    problem = load(pkgs, "subtasks")
    full = judge.judge(problem, "subtasks", packages.SUM_FAST, "cpp17", Options(scoring="ioi"))
    assert (full.verdict, full.score, full.max_score) == ("AC", 100.0, 100.0)
    partial = judge.judge(problem, "subtasks", packages.SUM_SLOW, "cpp17", Options(scoring="ioi"))
    assert partial.score == 30.0 and partial.max_score == 100.0
    assert partial.verdict == "TLE"
    verdicts = {t.testcase_no: t.verdict for t in partial.testcases}
    assert verdicts[4] == "TLE" and verdicts[5] == "SK"  # complete-group stops at the failure
    assert [g["score"] for g in partial.groups] == [0.0, 30.0, 0.0]


def test_ioi_dependency_skips_later_groups(judge: Judge, pkgs: Path) -> None:
    problem = load(pkgs, "subtasks")
    # Wrong on everything: group 1 fails, so group 2 (depends on 1) is skipped.
    wrong = '#include <cstdio>\nint main(){puts("0");}'
    result = judge.judge(problem, "subtasks", wrong, "cpp17", Options(scoring="ioi"))
    assert result.score == 0.0
    assert result.groups[2]["skipped"] is True


def test_file_io(judge: Judge, pkgs: Path) -> None:
    problem = load(pkgs, "fileio")
    source = (pkgs / "fileio/solutions/main.cpp").read_text()
    assert judge.judge(problem, "fileio", source, "cpp17").verdict == "AC"


def test_limit_override(judge: Judge, pkgs: Path) -> None:
    problem = load(pkgs, "subtasks")
    # A contest can loosen the limit for its own round.
    result = judge.judge(
        problem, "subtasks", packages.SUM_SLOW, "cpp17", Options(scoring="ioi", time_limit_ms=60000)
    )
    assert result.score == 100.0
