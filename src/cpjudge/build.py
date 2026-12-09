"""Verifying a package before anyone is judged against it.

The point is to find a broken problem at upload time instead of at minute
40 of a contest with 3,000 people in it. A build:

1. compiles the checker, interactor and validators;
2. checks every test input exists, and runs the validators over them;
3. generates any missing answers by running the main solution;
4. judges every tagged solution and confirms it gets the verdict its tag
   promises (a "wrong-answer" solution that passes means the tests are weak);
5. warns when the main solution is close to the time limit.

Errors block the version from being used; warnings are shown to the setter.
"""

from __future__ import annotations

import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cpjudge import languages
from cpjudge.judge import Judge, JudgeSystemError, Options, _clip
from cpjudge.polygon import Problem
from cpjudge.sandbox import Limits

EXPECTED = {
    "main": {"AC"},
    "accepted": {"AC"},
    "wrong-answer": {"WA"},
    "presentation-error": {"WA", "PE"},
    "time-limit-exceeded": {"TLE", "ILE"},
    "time-limit-exceeded-or-accepted": {"TLE", "ILE", "AC"},
    "time-limit-exceeded-or-memory-limit-exceeded": {"TLE", "ILE", "MLE"},
    "memory-limit-exceeded": {"MLE"},
    "rejected": {"WA", "PE", "TLE", "ILE", "MLE", "RE", "OLE"},
    "failed": {"RE"},
}
MAX_SOLUTIONS = 20
VALIDATOR_LIMITS = Limits(time_ms=10_000, wall_ms=20_000, memory_mb=1024)


@dataclass
class BuildReport:
    ok: bool = True
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    title: str = ""
    tests: int = 0
    samples: int = 0
    interactive: bool = False
    time_limit_ms: int = 0
    memory_limit_mb: int = 0
    input_file: str = ""
    output_file: str = ""
    groups: list[dict[str, Any]] = field(default_factory=list)
    max_score: float = 0.0
    answers_generated: int = 0
    solutions: list[dict[str, Any]] = field(default_factory=list)
    duration_s: float = 0.0
    artifact: str | None = None

    def error(self, message: str) -> None:
        self.ok = False
        self.errors.append(message)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def _validate(judge: Judge, problem: Problem, digest: str, report: BuildReport) -> None:
    for i, program in enumerate(problem.validators):
        try:
            validator = judge.helper(problem, program, f"validator{i}", digest)
        except JudgeSystemError as exc:
            report.error(f"validator {program.path}: {exc}")
            continue
        for test in problem.tests:
            source = problem.root / test.input_path
            if not source.exists():
                continue
            box = judge.checker_box
            box.init()
            try:
                box.put("validator", validator, executable=True)
                box.put("input.txt", source)
                argv = ["./validator", "--testset", "tests"]
                if test.group:
                    argv += ["--group", test.group]
                run = box.run(
                    argv, VALIDATOR_LIMITS, stdin="input.txt", stdout="v.out", stderr="v.err"
                )
                message = _clip(box.read("v.err") or box.read("v.out"), 300).strip()
            finally:
                box.cleanup()
            if not run.ok:
                report.error(f"test {test.index} fails validation: {message or run.status}")


def _generate_answers(judge: Judge, problem: Problem, report: BuildReport) -> list[int]:
    missing = [t for t in problem.tests if not (problem.root / t.answer_path).exists()]
    if not missing or problem.interactive:
        return []
    main = next((s for s in problem.solutions if s.tag == "main"), None)
    if main is None:
        report.error(
            f"{len(missing)} answer file(s) are missing and there is no main solution to make them"
        )
        return []
    lang = languages.resolve(main.language)
    compiled = judge.compile((problem.root / main.path).read_text(errors="replace"), lang)
    if not compiled.ok:
        report.error(f"main solution does not compile:\n{compiled.output[:2000]}")
        return []
    limits = judge._limits(problem, lang, Options())
    out_dir = problem.root / ".generated"
    out_dir.mkdir(exist_ok=True)
    made = []
    for test in missing:
        run, output, _ = judge._run_standard(
            problem, compiled, lang, limits, problem.root / test.input_path
        )
        if not run.ok:
            report.error(
                f"main solution failed on test {test.index} ({run.status}) "
                "while generating its answer"
            )
            continue
        (out_dir / f"{test.index:03d}.a").write_bytes(output)
        made.append(test.index)
    return made


def build(
    judge: Judge, problem: Problem, digest: str, *, work_dir: Path | None = None
) -> BuildReport:
    started = time.monotonic()
    report = BuildReport(
        title=problem.title,
        tests=len(problem.tests),
        samples=sum(1 for t in problem.tests if t.sample),
        interactive=problem.interactive,
        time_limit_ms=problem.time_limit_ms,
        memory_limit_mb=problem.memory_limit_mb,
        input_file=problem.input_file,
        output_file=problem.output_file,
    )
    for group in problem.groups.values():
        report.groups.append(
            {
                "name": group.name,
                "points": problem.group_max(group),
                "policy": group.policy,
                "dependencies": group.dependencies,
                "tests": group.tests,
            }
        )
    report.max_score = (
        sum(g["points"] for g in report.groups)
        if report.groups
        else sum(t.points for t in problem.tests)
    )

    missing_inputs = [t.index for t in problem.tests if not (problem.root / t.input_path).exists()]
    if missing_inputs:
        report.error(
            f"input file(s) missing for test(s) {missing_inputs[:10]}. "
            "Generated tests must be in the "
            "package: in Polygon choose Package → Full (linux) and upload that zip."
        )
    if not report.samples:
        report.warnings.append(
            "No test is marked as a sample, so the statement will show no examples."
        )

    for role, program in (("checker", problem.checker), ("interactor", problem.interactor)):
        if program is None:
            continue
        try:
            judge.helper(problem, program, role, digest)
        except JudgeSystemError as exc:
            report.error(f"{role}: {exc}")
    if not report.ok:
        report.duration_s = round(time.monotonic() - started, 2)
        return report

    _validate(judge, problem, digest, report)
    generated = _generate_answers(judge, problem, report)
    report.answers_generated = len(generated)
    if generated and work_dir is not None:
        artifact = work_dir / "answers.zip"
        with zipfile.ZipFile(artifact, "w", zipfile.ZIP_DEFLATED) as zf:
            for index in generated:
                zf.write(problem.root / ".generated" / f"{index:03d}.a", f"{index:03d}.a")
        report.artifact = str(artifact)
    if not report.ok:
        report.duration_s = round(time.monotonic() - started, 2)
        return report

    if not problem.solutions:
        report.warnings.append(
            "The package has no solutions, so nothing confirms the tests are right."
        )
    scoring = "ioi" if problem.has_points else "icpc"
    for solution in problem.solutions[:MAX_SOLUTIONS]:
        entry: dict[str, Any] = {
            "name": solution.name,
            "tag": solution.tag,
            "language": solution.language,
        }
        try:
            lang = languages.resolve(solution.language)
        except languages.UnknownLanguage:
            entry.update(verdict="", ok=None, note="language not available on the judge")
            report.solutions.append(entry)
            report.warnings.append(
                f"{solution.name}: {solution.language} is not available, so it was not run"
            )
            continue
        entry["language"] = lang.id
        source = (problem.root / solution.path).read_text(errors="replace")
        try:
            result = judge.judge(problem, digest, source, lang.id, Options(scoring="icpc"))
            scored = (
                judge.judge(problem, digest, source, lang.id, Options(scoring="ioi"))
                if scoring == "ioi" and solution.tag in ("main", "accepted")
                else None
            )
        except JudgeSystemError as exc:
            report.error(f"{solution.name}: the judge failed: {exc}")
            continue
        expected = EXPECTED.get(solution.tag)
        ok = expected is None or result.verdict in expected
        entry.update(
            verdict=result.verdict,
            expected=sorted(expected) if expected else [],
            ok=ok,
            failed_test=result.first_failed_test,
            max_time_ms=result.max_runtime_ms,
            max_memory_kb=result.max_memory_kb,
        )
        if scored is not None:
            entry["score"] = scored.score
            entry["max_score"] = scored.max_score
        report.solutions.append(entry)
        if not ok:
            report.error(
                f"{solution.name} is tagged {solution.tag} but got {result.verdict}"
                + (f" on test {result.first_failed_test}" if result.first_failed_test else "")
            )
        if solution.tag == "main" and result.verdict == "AC":
            budget = problem.time_limit_ms * lang.tl_multiplier
            if result.max_runtime_ms * 2 > budget:
                report.warnings.append(
                    f"Main solution takes {result.max_runtime_ms} ms "
                    f"of the {int(budget)} ms limit; "
                    "leave at least 2x headroom."
                )
    if not any(s.tag == "main" for s in problem.solutions):
        report.warnings.append("No solution is tagged main.")
    report.duration_s = round(time.monotonic() - started, 2)
    return report
