"""Judging one submission against one Polygon problem.

The flow is the one every contestant already knows from Codeforces:

* compile (in the sandbox: a compiler is happy to read ``/dev/random`` or
  ``#include`` a 4 GB file if asked);
* run the tests in order, each in a fresh box;
* ask the setter's testlib checker about each output;
* ICPC: stop at the first failure and report "Wrong answer on test 7";
* IOI: score each group, honouring its policy and dependencies.

A failure of *ours* (sandbox, checker crash, checker FAIL) raises
``JudgeSystemError``. It must never become a verdict: a candidate charged a
penalty for our checker's bug is the worst thing a judge can do.
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from cpjudge import languages
from cpjudge.languages import Language
from cpjudge.polygon import Problem, Program
from cpjudge.sandbox import Limits, RunResult, Sandbox, SandboxError

COMPILE_LIMITS = Limits(
    time_ms=30_000,
    wall_ms=60_000,
    memory_mb=2048,
    processes=32,
    output_mb=256,
    address_space_limit=False,
)
HELPER_LIMITS = Limits(
    time_ms=20_000,
    wall_ms=40_000,
    memory_mb=2048,
    processes=1,
    output_mb=256,
)
MAX_COMPILE_OUTPUT = 16 * 1024
MAX_CHECKER_MESSAGE = 512
MAX_SHOWN_OUTPUT = 32 * 1024
SIGXFSZ = 25

# Verdict precedence when one has to be chosen for a whole submission.
VERDICTS = ("AC", "WA", "PE", "RE", "OLE", "MLE", "TLE", "ILE", "CE", "SK", "SE")


class JudgeSystemError(RuntimeError):
    """Something on our side failed. The job should go to another judge."""


@dataclass
class CompileResult:
    ok: bool
    output: str
    artifacts: dict[str, bytes] = field(default_factory=dict)
    """File name in the box → bytes, copied into every run box."""
    source: str = ""


@dataclass
class TestResult:
    testcase_no: int
    verdict: str
    runtime_ms: int = 0
    memory_kb: int = 0
    exit_code: int = 0
    checker_message: str = ""
    group: str | None = None
    points: float = 0.0
    max_points: float = 0.0
    sample: bool = False
    label: str = ""
    stdout: str | None = None
    stderr: str | None = None


@dataclass
class JudgeResult:
    verdict: str
    passed_count: int
    total_count: int
    max_runtime_ms: int
    max_memory_kb: int
    compile_output: str
    testcases: list[TestResult]
    score: float = 0.0
    """Points earned (IOI), in the package's own units."""
    max_score: float = 0.0
    first_failed_test: int | None = None
    groups: list[dict[str, Any]] = field(default_factory=list)

    def to_payload(self) -> dict[str, Any]:
        data = asdict(self)
        data["testcases"] = [
            {k: v for k, v in asdict(t).items() if v is not None} | {"kind": "io"}
            for t in self.testcases
        ]
        return data


@dataclass
class Options:
    scoring: str = "icpc"
    """``icpc``: stop at the first failure. ``ioi``: score groups."""
    tests: str = "all"
    """``all``, ``samples`` (a candidate's run), or ``custom``."""
    time_limit_ms: int | None = None
    memory_limit_mb: int | None = None
    custom_cases: list[dict[str, Any]] | None = None
    run_all_tests: bool = False
    """ICPC only: keep going after a failure (staff views, solution checks)."""


def _clip(data: bytes, limit: int) -> str:
    text = data[:limit].decode("utf-8", errors="replace")
    return text + ("\n… truncated" if len(data) > limit else "")


def _rank(verdict: str) -> int:
    return VERDICTS.index(verdict) if verdict in VERDICTS else len(VERDICTS)


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class Judge:
    """Judges submissions on one worker slot.

    ``box_base`` must be unique per concurrent slot; the slot uses
    ``box_base``, ``box_base + 1`` and ``box_base + 2``.
    """

    def __init__(self, box_base: int, cache_dir: Path, *, cgroups: bool | None = None) -> None:
        self.run_box = Sandbox(box_base, cgroups=cgroups)
        self.checker_box = Sandbox(box_base + 1, cgroups=cgroups)
        self.interactor_box = Sandbox(box_base + 2, cgroups=cgroups)
        self.cache_dir = cache_dir

    # ── compilation ────────────────────────────────────────────────────

    def compile(self, source: str, lang: Language) -> CompileResult:
        name = languages.source_name(lang, source)
        box = self.run_box
        box.init()
        try:
            box.put(name, source.encode("utf-8"))
            if lang.compile is None:
                return CompileResult(
                    ok=True, output="", artifacts={name: source.encode()}, source=source
                )
            argv = [p.replace("{src}", name).replace("{exe}", "main") for p in lang.compile]
            result = box.run(
                argv,
                COMPILE_LIMITS,
                stdout="compile.out",
                stderr="compile.err",
                env={"TMPDIR": "/tmp"},
                dirs=self._lang_dirs(lang),
            )
            output = _clip(box.read("compile.out") + box.read("compile.err"), MAX_COMPILE_OUTPUT)
            if result.status == "TO":
                return CompileResult(ok=False, output=output + "\nCompilation took too long.")
            if result.status == "ML":
                return CompileResult(
                    ok=False, output=output + "\nCompilation used too much memory."
                )
            if not result.ok:
                return CompileResult(ok=False, output=output)
            artifacts: dict[str, bytes] = {}
            for entry in box.box.iterdir():
                if entry.name in ("compile.out", "compile.err") or entry.is_dir():
                    continue
                if lang.id == "java21" and not entry.name.endswith(".class"):
                    continue
                if lang.id in ("python3",) and entry.name != name:
                    continue
                if lang.compile and lang.id not in ("java21", "python3") and entry.name != "main":
                    continue
                artifacts[entry.name] = entry.read_bytes()
            if not artifacts:
                return CompileResult(
                    ok=False, output=output + "\nThe compiler produced nothing to run."
                )
            return CompileResult(ok=True, output=output, artifacts=artifacts, source=source)
        finally:
            box.cleanup()

    @staticmethod
    def _lang_dirs(lang: Language) -> list[str]:
        if lang.id != "java21":
            return []
        return [f"{d}" for d in ("/etc/java-21-openjdk",) if Path(d).exists()]

    def helper(self, problem: Problem, program: Program, role: str, digest: str) -> Path:
        """A compiled checker/interactor/validator, cached per package digest.

        Compiled once per judge host and package. The lock keeps two slots
        from compiling the same checker at once and racing on the output.
        """
        target = self.cache_dir / "helpers" / digest / role
        if target.exists():
            return target
        with _locked(self.cache_dir / "helpers" / digest / f".{role}.lock"):
            if target.exists():
                return target
            lang = languages.resolve(program.language)
            if lang.id not in ("cpp17", "cpp20", "cpp23"):
                raise JudgeSystemError(f"{role} must be written in C++ (got {program.language})")
            source_path = problem.root / program.path
            if not source_path.exists():
                raise JudgeSystemError(f"{role} source {program.path} is missing from the package")
            box = self.checker_box
            box.init()
            try:
                for resource in problem.resources:
                    src = problem.root / resource
                    if src.exists():
                        box.put(os.path.basename(resource), src)
                box.put("helper.cpp", source_path)
                argv = [
                    "/usr/bin/g++",
                    "-std=gnu++17",
                    "-O2",
                    "-pipe",
                    "-static",
                    "-o",
                    "helper",
                    "helper.cpp",
                ]
                if lang.id in ("cpp20", "cpp23"):
                    argv[1] = "-std=gnu++20"
                result = box.run(
                    argv, COMPILE_LIMITS, stdout="c.out", stderr="c.err", env={"TMPDIR": "/tmp"}
                )
                if not result.ok:
                    raise JudgeSystemError(
                        f"{role} does not compile: "
                        + _clip(box.read("c.out") + box.read("c.err"), 2000)
                    )
                tmp = target.with_suffix(".tmp")
                tmp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(box.box / "helper", tmp)
                os.chmod(tmp, 0o755)
                tmp.rename(target)
            finally:
                box.cleanup()
        return target

    # ── running ────────────────────────────────────────────────────────

    def _limits(self, problem: Problem, lang: Language, opts: Options) -> Limits:
        base_tl = opts.time_limit_ms or problem.time_limit_ms
        tl = int(base_tl * lang.tl_multiplier)
        ml = (opts.memory_limit_mb or problem.memory_limit_mb) + lang.extra_memory_mb
        return Limits(
            time_ms=tl,
            wall_ms=max(tl * 3, tl + 2000),
            memory_mb=ml,
            processes=lang.processes,
            address_space_limit=lang.address_space_limit,
        )

    def _solution_verdict(self, run: RunResult, stderr: bytes, interactive: bool) -> str | None:
        """The verdict from the run alone, or None if the checker decides."""
        if run.status == "TO":
            if interactive and run.time_ms < run.wall_ms // 3:
                return "ILE"
            return "TLE"
        if run.status == "ML" or any(
            marker in stderr
            for marker in (b"java.lang.OutOfMemoryError", b"std::bad_alloc", b"MemoryError")
        ):
            return "MLE"
        if run.status == "SG" and run.signal == SIGXFSZ:
            return "OLE"
        if run.status in ("RE", "SG"):
            return "RE"
        return None

    def _check(
        self,
        checker: Path,
        input_data: Path | bytes,
        output: bytes,
        answer: Path | bytes,
    ) -> tuple[str, str, float | None]:
        """Run the testlib checker: (verdict, message, partial points)."""
        box = self.checker_box
        box.init()
        try:
            box.put("checker", checker, executable=True)
            box.put("input.txt", input_data)
            box.put("output.txt", output)
            box.put("answer.txt", answer)
            run = box.run(
                ["./checker", "input.txt", "output.txt", "answer.txt"],
                HELPER_LIMITS,
                stdout="checker.out",
                stderr="checker.err",
            )
            message = _clip(
                box.read("checker.err") or box.read("checker.out"), MAX_CHECKER_MESSAGE
            ).strip()
        finally:
            box.cleanup()
        if run.status in ("TO", "ML", "SG"):
            raise JudgeSystemError(f"checker crashed ({run.status}): {message}")
        code = run.exit_code if run.status == "RE" else 0
        if code == 0:
            return "AC", message, None
        if code == 1:
            return "WA", message, None
        if code in (2, 4):
            return "PE", message, None
        if code == 7:
            match = re.search(r"points\s+([0-9.eE+-]+)", message) or re.match(
                r"\s*([0-9.eE+-]+)", message
            )
            points = float(match.group(1)) if match else 0.0
            return ("AC" if points > 0 else "WA"), message, points
        raise JudgeSystemError(f"checker failed (exit {code}): {message}")

    def _run_standard(
        self,
        problem: Problem,
        compiled: CompileResult,
        lang: Language,
        limits: Limits,
        input_data: Path | bytes,
    ) -> tuple[RunResult, bytes, bytes]:
        box = self.run_box
        box.init()
        try:
            for name, data in compiled.artifacts.items():
                box.put(name, data, executable=True)
            box.put("input.txt", input_data)
            if problem.input_file:
                box.put(problem.input_file, input_data)
            argv = languages.run_argv(
                lang, compiled.source, limits.memory_mb - lang.extra_memory_mb
            )
            run = box.run(
                argv,
                limits,
                stdin="input.txt",
                stdout="stdout.txt",
                stderr="stderr.txt",
                dirs=self._lang_dirs(lang),
            )
            if problem.output_file:
                output = box.read(problem.output_file)
            else:
                output = box.read("stdout.txt")
            return run, output, box.read("stderr.txt", 64 * 1024)
        finally:
            box.cleanup()

    def _run_interactive(
        self,
        problem: Problem,
        interactor: Path,
        compiled: CompileResult,
        lang: Language,
        limits: Limits,
        input_data: Path | bytes,
        answer: Path | bytes,
    ) -> tuple[RunResult, bytes, bytes, str, str]:
        """Solution and interactor in two boxes with crossed pipes.

        Returns the solution's run, the interactor's output file (what the
        checker reads), the solution's stderr, the interactor's verdict and
        its message.
        """
        sol, inter = self.run_box, self.interactor_box
        sol.init()
        inter.init()
        try:
            for name, data in compiled.artifacts.items():
                sol.put(name, data, executable=True)
            inter.put("interactor", interactor, executable=True)
            inter.put("input.txt", input_data)
            inter.put("answer.txt", answer)
            inter.put("output.txt", b"")

            to_int_r, to_int_w = os.pipe()
            to_sol_r, to_sol_w = os.pipe()
            sol_meta = sol.box.parent / "meta.txt"
            int_meta = inter.box.parent / "meta.txt"
            int_limits = Limits(
                time_ms=max(limits.time_ms * 2, 5000),
                wall_ms=limits.wall_ms + 5000,
                memory_mb=1024,
                processes=1,
            )
            argv = languages.run_argv(
                lang, compiled.source, limits.memory_mb - lang.extra_memory_mb
            )
            sol_cmd = sol.command(
                argv, limits, meta=sol_meta, stderr="stderr.txt", dirs=self._lang_dirs(lang)
            )
            int_cmd = inter.command(
                ["./interactor", "input.txt", "output.txt", "answer.txt"],
                int_limits,
                meta=int_meta,
                stderr="interactor.err",
            )
            try:
                int_proc = subprocess.Popen(
                    int_cmd, stdin=to_int_r, stdout=to_sol_w, stderr=subprocess.PIPE, pass_fds=()
                )
                sol_proc = subprocess.Popen(
                    sol_cmd, stdin=to_sol_r, stdout=to_int_w, stderr=subprocess.PIPE
                )
            finally:
                for fd in (to_int_r, to_int_w, to_sol_r, to_sol_w):
                    os.close(fd)
            sol_log = sol_proc.communicate()[1].decode(errors="replace")
            int_log = int_proc.communicate()[1].decode(errors="replace")
            sol_run = sol.result(sol_meta, limits, sol_proc.returncode, sol_log)
            int_run = inter.result(int_meta, int_limits, int_proc.returncode, int_log)
            message = _clip(inter.read("interactor.err"), MAX_CHECKER_MESSAGE).strip()
            if int_run.status in ("TO", "ML", "SG"):
                if int_run.status == "TO" and sol_run.status == "TO":
                    int_verdict = "AC"  # the solution hung; its own verdict wins
                else:
                    raise JudgeSystemError(f"interactor crashed ({int_run.status}): {message}")
            else:
                code = int_run.exit_code if int_run.status == "RE" else 0
                int_verdict = {0: "AC", 1: "WA", 2: "PE", 4: "PE"}.get(code, "")
                if not int_verdict:
                    raise JudgeSystemError(f"interactor failed (exit {code}): {message}")
            return (
                sol_run,
                inter.read("output.txt"),
                sol.read("stderr.txt", 64 * 1024),
                int_verdict,
                message,
            )
        finally:
            sol.cleanup()
            inter.cleanup()

    def run_test(
        self,
        problem: Problem,
        compiled: CompileResult,
        lang: Language,
        limits: Limits,
        checker: Path,
        interactor: Path | None,
        input_data: Path | bytes,
        answer: Path | bytes,
        *,
        show_output: bool,
    ) -> TestResult:
        if interactor is not None:
            run, output, stderr, int_verdict, int_message = self._run_interactive(
                problem, interactor, compiled, lang, limits, input_data, answer
            )
            verdict = self._solution_verdict(run, stderr, interactive=True)
            message = ""
            if verdict is None or verdict == "RE":
                # The interactor saw the protocol broken before the crash
                # (often the crash *is* the reaction to a WA): it wins.
                if int_verdict in ("WA", "PE"):
                    verdict, message = int_verdict, int_message
            points = None
            if verdict is None:
                verdict, message, points = self._check(checker, input_data, output, answer)
        else:
            run, output, stderr = self._run_standard(problem, compiled, lang, limits, input_data)
            verdict = self._solution_verdict(run, stderr, interactive=False)
            message, points = "", None
            if verdict is None:
                verdict, message, points = self._check(checker, input_data, output, answer)
        result = TestResult(
            testcase_no=0,
            verdict=verdict,
            runtime_ms=run.time_ms,
            memory_kb=run.memory_kb,
            exit_code=run.exit_code
            if run.status == "RE"
            else (128 + run.signal if run.signal else 0),
            checker_message=message,
            points=points if points is not None else 0.0,
        )
        if show_output:
            result.stdout = _clip(output, MAX_SHOWN_OUTPUT)
            result.stderr = _clip(stderr, 4096)
        return result

    # ── a whole submission ─────────────────────────────────────────────

    def judge(
        self, problem: Problem, digest: str, source: str, language: str, opts: Options | None = None
    ) -> JudgeResult:
        opts = opts or Options()
        lang = languages.resolve(language)
        checker = self.helper(problem, problem.checker, "checker", digest)  # type: ignore[arg-type]
        interactor = (
            self.helper(problem, problem.interactor, "interactor", digest)
            if problem.interactor
            else None
        )
        compiled = self.compile(source, lang)
        if not compiled.ok:
            return JudgeResult(
                verdict="CE",
                passed_count=0,
                total_count=0,
                max_runtime_ms=0,
                max_memory_kb=0,
                compile_output=compiled.output,
                testcases=[],
            )
        limits = self._limits(problem, lang, opts)
        try:
            if opts.tests == "custom":
                result = self._custom(problem, compiled, lang, limits, checker, interactor, opts)
            elif opts.scoring == "ioi" and opts.tests == "all":
                result = self._ioi(problem, compiled, lang, limits, checker, interactor)
            else:
                result = self._icpc(problem, compiled, lang, limits, checker, interactor, opts)
        except SandboxError as exc:
            raise JudgeSystemError(str(exc)) from exc
        result.compile_output = compiled.output
        return result

    def _answer(self, problem: Problem, index: int) -> Path:
        test = problem.tests[index - 1]
        path = problem.root / test.answer_path
        if not path.exists():
            generated = problem.root / ".generated" / f"{index:03d}.a"
            if generated.exists():
                return generated
            if problem.interactive:
                return problem.root / test.input_path
            raise JudgeSystemError(f"answer for test {index} is missing; rebuild the package")
        return path

    def _input(self, problem: Problem, index: int) -> Path:
        path = problem.root / problem.tests[index - 1].input_path
        if not path.exists():
            raise JudgeSystemError(f"input for test {index} is missing; rebuild the package")
        return path

    def _one(
        self, problem, compiled, lang, limits, checker, interactor, index, show_output
    ) -> TestResult:
        test = problem.tests[index - 1]
        result = self.run_test(
            problem,
            compiled,
            lang,
            limits,
            checker,
            interactor,
            self._input(problem, index),
            self._answer(problem, index),
            show_output=show_output,
        )
        result.testcase_no = index
        result.group = test.group
        result.sample = test.sample
        result.label = f"Test {index}" + (" (sample)" if test.sample else "")
        return result

    def _icpc(
        self, problem, compiled, lang, limits, checker, interactor, opts: Options
    ) -> JudgeResult:
        samples_only = opts.tests == "samples"
        indices = (
            [t.index for t in problem.tests if t.sample]
            if samples_only
            else [t.index for t in problem.tests]
        )
        if samples_only and not indices:
            indices = [problem.tests[0].index]
        results: list[TestResult] = []
        verdict, first_failed = "AC", None
        for index in indices:
            test = problem.tests[index - 1]
            r = self._one(
                problem,
                compiled,
                lang,
                limits,
                checker,
                interactor,
                index,
                show_output=samples_only or test.sample,
            )
            if not (samples_only or test.sample):
                r.checker_message = ""  # hidden test: the message could carry the answer
            if r.verdict == "PE":
                r.verdict = "WA"
            results.append(r)
            if r.verdict != "AC" and first_failed is None:
                verdict, first_failed = r.verdict, index
                if not (samples_only or opts.run_all_tests):
                    break
        return JudgeResult(
            verdict=verdict,
            passed_count=sum(1 for r in results if r.verdict == "AC"),
            total_count=len(indices),
            max_runtime_ms=max((r.runtime_ms for r in results), default=0),
            max_memory_kb=max((r.memory_kb for r in results), default=0),
            compile_output="",
            testcases=results,
            first_failed_test=first_failed,
        )

    def _ioi(self, problem, compiled, lang, limits, checker, interactor) -> JudgeResult:
        groups = list(problem.groups.values())
        loose = [t.index for t in problem.tests if t.group is None]
        if not groups:
            # No groups: every test stands alone with its own points, or, with
            # no points anywhere, the problem is worth 100 all-or-nothing.
            from cpjudge.polygon import Group

            if problem.has_points:
                groups = [Group(name="", points=None, policy="each-test", tests=loose)]
            else:
                groups = [Group(name="", points=100.0, policy="complete-group", tests=loose)]
            loose = []
        elif loose:
            from cpjudge.polygon import Group

            groups = [Group(name="", points=None, policy="each-test", tests=loose), *groups]

        results: list[TestResult] = []
        passed_groups: set[str] = set()
        summary: list[dict[str, Any]] = []
        score = max_score = 0.0
        verdict, first_failed = "AC", None
        for group in groups:
            gmax = (
                group.points
                if group.points is not None
                else sum(problem.tests[i - 1].points for i in group.tests)
            )
            max_score += gmax
            gscore, gok = 0.0, True
            blocked = [d for d in group.dependencies if d not in passed_groups]
            for index in group.tests:
                test = problem.tests[index - 1]
                if blocked or (not gok and group.policy == "complete-group"):
                    r = TestResult(
                        testcase_no=index,
                        verdict="SK",
                        group=group.name or None,
                        sample=test.sample,
                        label=f"Test {index}",
                        max_points=test.points,
                    )
                    results.append(r)
                    continue
                r = self._one(
                    problem,
                    compiled,
                    lang,
                    limits,
                    checker,
                    interactor,
                    index,
                    show_output=test.sample,
                )
                if not test.sample:
                    r.checker_message = ""
                if r.verdict == "PE":
                    r.verdict = "WA"
                r.max_points = test.points
                if r.verdict == "AC":
                    earned = min(r.points, test.points) if r.points else test.points
                    r.points = earned
                    if group.policy == "each-test":
                        gscore += earned
                else:
                    r.points = 0.0
                    gok = False
                    if first_failed is None:
                        first_failed, verdict = index, r.verdict
                results.append(r)
            if blocked:
                gok = False
            if group.policy == "complete-group":
                gscore = gmax if gok else 0.0
            if gok:
                passed_groups.add(group.name)
            score += gscore
            summary.append(
                {
                    "group": group.name,
                    "score": gscore,
                    "max_score": gmax,
                    "passed": gok,
                    "skipped": bool(blocked),
                    "policy": group.policy,
                    "feedback": group.feedback,
                }
            )
        judged = [r for r in results if r.verdict != "SK"]
        return JudgeResult(
            verdict=verdict,
            passed_count=sum(1 for r in judged if r.verdict == "AC"),
            total_count=len(results),
            max_runtime_ms=max((r.runtime_ms for r in judged), default=0),
            max_memory_kb=max((r.memory_kb for r in judged), default=0),
            compile_output="",
            testcases=sorted(results, key=lambda r: r.testcase_no),
            score=round(score, 6),
            max_score=round(max_score, 6),
            first_failed_test=first_failed,
            groups=summary,
        )

    def _custom(
        self, problem, compiled, lang, limits, checker, interactor, opts: Options
    ) -> JudgeResult:
        cases = opts.custom_cases or []
        if not cases:
            raise JudgeSystemError("a custom run needs at least one case")
        results: list[TestResult] = []
        for i, case in enumerate(cases[:10], 1):
            input_data = str(case.get("input") or "").encode()
            expected = case.get("expected")
            if interactor is not None:
                r = self.run_test(
                    problem,
                    compiled,
                    lang,
                    limits,
                    checker,
                    interactor,
                    input_data,
                    (expected or "").encode(),
                    show_output=True,
                )
                if expected is None and r.verdict in ("WA", "PE"):
                    r.verdict = ""
            else:
                run, output, stderr = self._run_standard(
                    problem, compiled, lang, limits, input_data
                )
                verdict = self._solution_verdict(run, stderr, interactive=False) or ""
                message = ""
                if not verdict and expected is not None:
                    verdict, message, _ = self._check(
                        checker, input_data, output, str(expected).encode()
                    )
                    if verdict == "PE":
                        verdict = "WA"
                r = TestResult(
                    testcase_no=i,
                    verdict=verdict,
                    runtime_ms=run.time_ms,
                    memory_kb=run.memory_kb,
                    exit_code=run.exit_code,
                    checker_message=message,
                    stdout=_clip(output, MAX_SHOWN_OUTPUT),
                    stderr=_clip(stderr, 4096),
                )
            r.testcase_no = i
            r.label = str(case.get("label") or f"Case {i}")[:64]
            results.append(r)
        judged = [r.verdict for r in results if r.verdict]
        verdict = max(judged, key=_rank) if judged else "AC"
        return JudgeResult(
            verdict=verdict,
            passed_count=sum(1 for v in judged if v == "AC"),
            total_count=len(results),
            max_runtime_ms=max((r.runtime_ms for r in results), default=0),
            max_memory_kb=max((r.memory_kb for r in results), default=0),
            compile_output="",
            testcases=results,
        )


def temp_dir(cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="job-", dir=cache_dir))
