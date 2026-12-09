"""Command line: judge or build locally, run the daemon, check a host."""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from cpjudge import __version__, languages, polygon
from cpjudge.build import build
from cpjudge.judge import Judge, Options
from cpjudge.sandbox import cgroups_available


def _problem(path: str, scratch: Path) -> tuple[polygon.Problem, str]:
    source = Path(path)
    root = source if source.is_dir() else polygon.extract(source, scratch / "pkg")
    return polygon.load(root), f"local-{abs(hash(str(source.resolve())))}"


def cmd_judge(args: argparse.Namespace) -> int:
    scratch = Path(tempfile.mkdtemp(prefix="cpjudge-"))
    try:
        problem, digest = _problem(args.package, scratch)
        judge = Judge(args.box, Path(args.cache))
        opts = Options(scoring=args.scoring, tests=args.tests)
        result = judge.judge(problem, digest, Path(args.source).read_text(), args.language, opts)
        print(json.dumps(result.to_payload(), indent=2))
        return 0
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def cmd_build(args: argparse.Namespace) -> int:
    scratch = Path(tempfile.mkdtemp(prefix="cpjudge-"))
    try:
        problem, digest = _problem(args.package, scratch)
        report = build(Judge(args.box, Path(args.cache)), problem, digest, work_dir=scratch)
        print(json.dumps(report.to_dict(), indent=2))
        return 0 if report.ok else 1
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def cmd_worker(_args: argparse.Namespace) -> int:
    from cpjudge.worker import Config, Worker

    Worker(Config.from_env()).run()
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    ok = True
    isolate = shutil.which("isolate")
    print(f"cp-judge {__version__}")
    print(f"isolate: {isolate or 'MISSING'}")
    ok &= bool(isolate)
    mode = "yes" if cgroups_available() else "no (memory via rlimit; development only)"
    print(f"cgroups v2: {mode}")
    for lang in languages.LANGUAGES.values():
        binary = (lang.compile or lang.run)[0]
        found = Path(binary).exists() or bool(shutil.which(binary))
        print(f"{lang.id:8} {binary:20} {'ok' if found else 'MISSING'}")
        ok &= found
    if isolate:
        proc = subprocess.run(["isolate", "--version"], capture_output=True, text=True)
        print(proc.stdout.splitlines()[0] if proc.stdout else proc.stderr)
        ok &= _sandbox_selftest()
    return 0 if ok else 1


SELFTEST = {
    "c": '#include <stdio.h>\nint main(){long a,b;scanf("%ld %ld",&a,&b);printf("%ld\\n",a+b);}',
    "cpp": "#include <bits/stdc++.h>\nint main(){long a,b;std::cin>>a>>b;std::cout<<a+b<<'\\n';}",
    "python": "a, b = map(int, input().split())\nprint(a + b)",
    "java": (
        "import java.util.*;\npublic class Sum { public static void main(String[] x) {"
        " Scanner s = new Scanner(System.in);"
        " System.out.println(s.nextLong() + s.nextLong()); } }"
    ),
}


def _sandbox_selftest() -> bool:
    """Compile and run a+b in every language, in the real sandbox."""
    from types import SimpleNamespace

    from cpjudge.sandbox import Limits

    ok = True
    with tempfile.TemporaryDirectory() as cache:
        judge = Judge(box_base=900, cache_dir=Path(cache))
        problem = SimpleNamespace(input_file="", output_file="")
        for lang in languages.LANGUAGES.values():
            family = "cpp" if lang.id.startswith("cpp") else lang.id.rstrip("0123456789")
            family = {"pypy": "python"}.get(family, family)
            source = SELFTEST[family]
            compiled = judge.compile(source, lang)
            if not compiled.ok:
                print(f"{lang.id:8} compile FAILED: {compiled.output[:300]}")
                ok = False
                continue
            limits = Limits(
                time_ms=int(2000 * lang.tl_multiplier),
                wall_ms=10000,
                memory_mb=256 + lang.extra_memory_mb,
                processes=lang.processes,
                address_space_limit=lang.address_space_limit,
            )
            run, out, err = judge._run_standard(problem, compiled, lang, limits, b"2 40\n")  # type: ignore[arg-type]
            good = run.ok and out.strip() == b"42"
            ok &= good
            print(f"{lang.id:8} run {'ok' if good else 'FAILED'} {run.time_ms} ms {err[:200]!r}")
    return ok


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(prog="cpjudge")
    sub = parser.add_subparsers(dest="command", required=True)

    for name, func in (("judge", cmd_judge), ("build", cmd_build)):
        p = sub.add_parser(name)
        p.add_argument("--package", required=True, help="Polygon package zip or directory")
        p.add_argument("--box", type=int, default=0)
        p.add_argument("--cache", default=str(Path(tempfile.gettempdir()) / "cpjudge-cache"))
        if name == "judge":
            p.add_argument("--source", required=True)
            p.add_argument("--language", default="cpp17")
            p.add_argument("--scoring", choices=["icpc", "ioi"], default="icpc")
            p.add_argument("--tests", choices=["all", "samples"], default="all")
        p.set_defaults(func=func)
    sub.add_parser("worker").set_defaults(func=cmd_worker)
    sub.add_parser("doctor").set_defaults(func=cmd_doctor)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
