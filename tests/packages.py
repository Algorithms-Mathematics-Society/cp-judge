"""Polygon-shaped packages for the tests, written the way Polygon exports them.

Real testlib.h and real standard checkers (tests/data), real problem.xml
layout. Nothing here is a mock of the format; a package these produce should
import into Polygon and back.
"""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path
from xml.sax.saxutils import quoteattr

DATA = Path(__file__).parent / "data"

A_PLUS_B_VALIDATOR = r"""
#include "testlib.h"
int main(int argc, char* argv[]) {
    registerValidation(argc, argv);
    inf.readLong(-1000000000LL, 1000000000LL, "a");
    inf.readSpace();
    inf.readLong(-1000000000LL, 1000000000LL, "b");
    inf.readEoln();
    inf.readEof();
}
"""

SOLUTIONS = {
    "main.cpp": '#include <cstdio>\nint main(){long long a,b;scanf("%lld %lld",&a,&b);printf("%lld\\n",a+b);}\n',
    "wa.cpp": '#include <cstdio>\nint main(){long long a,b;scanf("%lld %lld",&a,&b);printf("%lld\\n",a-b);}\n',
    "tle.cpp": '#include <cstdio>\nint main(){long long a,b;scanf("%lld %lld",&a,&b);volatile long long x=0;for(;;)x++;}\n',
    "ok.py": "a, b = map(int, input().split())\nprint(a + b)\n",
    "Sum.java": (
        "import java.util.*;\npublic class Sum { public static void main(String[] x) {"
        " Scanner s = new Scanner(System.in); long a = s.nextLong(), b = s.nextLong();"
        " System.out.println(a + b); } }\n"
    ),
}

GUESS_INTERACTOR = r"""
#include "testlib.h"
#include <string>
int main(int argc, char* argv[]) {
    registerInteraction(argc, argv);
    int n = inf.readInt();
    int secret = inf.readInt();
    std::cout << n << std::endl;
    int queries = 0;
    while (true) {
        std::string kind = ouf.readToken("[?!]");
        int x = ouf.readInt(1, n);
        if (kind == "!") {
            if (x != secret) quitf(_wa, "guessed %d, secret was %d", x, secret);
            tout << queries << std::endl;
            quitf(_ok, "found in %d queries", queries);
        }
        if (++queries > 30) quitf(_wa, "too many queries");
        std::cout << (x < secret ? "<" : (x > secret ? ">" : "=")) << std::endl;
    }
}
"""

GUESS_CHECKER = r"""
#include "testlib.h"
int main(int argc, char* argv[]) {
    registerTestlibCmd(argc, argv);
    int q = ouf.readInt();
    if (q > 30) quitf(_wa, "too many queries");
    quitf(_ok, "%d queries", q);
}
"""

GUESS_SOLUTION = r"""
#include <iostream>
#include <string>
int main() {
    int n; std::cin >> n;
    int lo = 1, hi = n;
    while (lo < hi) {
        int mid = (lo + hi) / 2;
        std::cout << "? " << mid << std::endl;
        std::string r; std::cin >> r;
        if (r == "=") { lo = hi = mid; break; }
        if (r == "<") lo = mid + 1; else hi = mid - 1;
    }
    std::cout << "! " << lo << std::endl;
}
"""

GUESS_WRONG = r"""
#include <iostream>
int main() { int n; std::cin >> n; std::cout << "! 1" << std::endl; }
"""

GUESS_SILENT = r"""
#include <iostream>
int main() { int n; std::cin >> n; int x; std::cin >> x; }
"""

SUM_FAST = r"""
#include <cstdio>
int main(){int n;scanf("%d",&n);long long s=0;for(int i=0;i<n;i++){long long x;scanf("%lld",&x);s+=x;}printf("%lld\n",s);}
"""

SUM_SLOW = r"""
#include <cstdio>
#include <vector>
int main(){int n;scanf("%d",&n);std::vector<long long>a(n);for(auto&x:a)scanf("%lld",&x);
long long s=0;for(int i=0;i<n;i++)for(int j=0;j<n;j++)if(i==j)s+=a[j];printf("%lld\n",s);}
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _problem_xml(
    name: str,
    title: str,
    tests: list[dict],
    *,
    groups: list[dict] | None = None,
    time_limit: int = 1000,
    memory_mb: int = 256,
    interactor: bool = False,
    validator: bool = True,
    solutions: list[tuple[str, str, str]] = (),
    input_file: str = "",
    output_file: str = "",
) -> str:
    tests_xml = "\n".join(
        "        <test method={m}{s}{g}{p}/>".format(
            m=quoteattr(t.get("method", "manual")),
            s=' sample="true"' if t.get("sample") else "",
            g=f' group="{t["group"]}"' if "group" in t else "",
            p=f' points="{t["points"]}"' if "points" in t else "",
        )
        for t in tests
    )
    groups_xml = ""
    if groups:
        rows = []
        for g in groups:
            deps = "".join(f'<dependency group="{d}"/>' for d in g.get("deps", []))
            points = f' points="{g["points"]}"' if "points" in g else ""
            rows.append(
                f'        <group feedback-policy="complete" name="{g["name"]}"{points} '
                f'points-policy="{g.get("policy", "complete-group")}">'
                + (f"<dependencies>{deps}</dependencies>" if deps else "")
                + "</group>"
            )
        groups_xml = "      <groups>\n" + "\n".join(rows) + "\n      </groups>\n"
    sol_xml = "\n".join(
        f'      <solution tag="{tag}"><source path="solutions/{f}" type="{t}"/></solution>'
        for f, tag, t in solutions
    )
    return f"""<?xml version="1.0" encoding="utf-8" standalone="no"?>
<problem revision="7" short-name="{name}" url="https://polygon.codeforces.com/p/ams/{name}">
  <names><name language="english" value={quoteattr(title)}/></names>
  <statements>
    <statement charset="UTF-8" language="english" mathjax="true" path="statements/english/problem.tex" type="application/x-tex"/>
  </statements>
  <judging cpu-name="Intel(R) Core(TM) i3-8100 CPU @ 3.60GHz" cpu-speed="3600" input-file="{input_file}" output-file="{output_file}">
    <testset name="tests">
      <time-limit>{time_limit}</time-limit>
      <memory-limit>{memory_mb * 1024 * 1024}</memory-limit>
      <test-count>{len(tests)}</test-count>
      <input-path-pattern>tests/%02d</input-path-pattern>
      <answer-path-pattern>tests/%02d.a</answer-path-pattern>
      <tests>
{tests_xml}
      </tests>
{groups_xml}    </testset>
  </judging>
  <files>
    <resources>
      <file path="files/olymp.sty"/>
      <file path="files/testlib.h" type="h.g++"/>
    </resources>
  </files>
  <assets>
    <checker name="std::check.cpp" type="testlib">
      <source path="files/check.cpp" type="cpp.g++17"/>
      <copy path="check.cpp"/>
    </checker>
{'    <interactor><source path="files/interactor.cpp" type="cpp.g++17"/></interactor>' if interactor else ""}
{'    <validators><validator><source path="files/val.cpp" type="cpp.g++17"/></validator></validators>' if validator else ""}
    <solutions>
{sol_xml}
    </solutions>
  </assets>
  <properties><property name="tests-wellformed" value="true"/></properties>
</problem>
"""


def _statement(root: Path, *, legend: str, image: bool = False) -> None:
    props = {
        "name": root.name,
        "legend": legend,
        "input": "Two integers $a$ and $b$ ($|a|, |b| \\le 10^9$).",
        "output": "Print $a + b$.",
        "notes": "",
        "sampleTests": [
            {
                "input": "1 2\n",
                "output": "3\n",
                "inputFile": "example.01",
                "outputFile": "example.01.a",
            }
        ],
    }
    import json

    _write(root / "statements/english/problem-properties.json", json.dumps(props))
    _write(root / "statements/english/problem.tex", legend)
    if image:
        # A real 1x1 PNG, referenced from the legend.
        (root / "statements/english/diagram.png").write_bytes(
            bytes.fromhex(
                "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
            )
        )


def _common(root: Path, checker: str) -> None:
    (root / "files").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(DATA / "testlib.h", root / "files/testlib.h")
    _write(root / "files/olymp.sty", "% olymp\n")
    if checker in ("wcmp", "ncmp"):
        shutil.copyfile(DATA / f"{checker}.cpp", root / "files/check.cpp")
    else:
        _write(root / "files/check.cpp", checker)


def a_plus_b(base: Path, *, answers: bool = True, image: bool = False) -> Path:
    root = base / "aplusb"
    _common(root, "ncmp")
    _write(root / "files/val.cpp", A_PLUS_B_VALIDATOR)
    cases = [("1 2\n", "3\n"), ("-5 5\n", "0\n"), ("1000000000 1000000000\n", "2000000000\n")]
    for i, (inp, ans) in enumerate(cases, 1):
        _write(root / f"tests/{i:02d}", inp)
        if answers:
            _write(root / f"tests/{i:02d}.a", ans)
    for name, src in SOLUTIONS.items():
        _write(root / f"solutions/{name}", src)
    _write(
        root / "problem.xml",
        _problem_xml(
            "aplusb",
            "A + B",
            [{"sample": True}, {}, {"method": "generated"}],
            solutions=[
                ("main.cpp", "main", "cpp.g++17"),
                ("wa.cpp", "wrong-answer", "cpp.g++17"),
                ("tle.cpp", "time-limit-exceeded", "cpp.g++17"),
                ("ok.py", "accepted", "python.3"),
                ("Sum.java", "accepted", "java21"),
            ],
        ),
    )
    _statement(
        root,
        legend="Add two numbers." + (" \\includegraphics{diagram.png}" if image else ""),
        image=image,
    )
    return root


def guess(base: Path) -> Path:
    root = base / "guess"
    _common(root, GUESS_CHECKER)
    _write(root / "files/interactor.cpp", GUESS_INTERACTOR)
    for i, (n, secret) in enumerate([(10, 7), (1000000, 1), (1000000, 999999)], 1):
        _write(root / f"tests/{i:02d}", f"{n} {secret}\n")
        _write(root / f"tests/{i:02d}.a", "0\n")
    _write(root / "solutions/main.cpp", GUESS_SOLUTION)
    _write(root / "solutions/wrong.cpp", GUESS_WRONG)
    _write(
        root / "problem.xml",
        _problem_xml(
            "guess",
            "Guess the Number",
            [{"sample": True}, {}, {}],
            interactor=True,
            validator=False,
            solutions=[
                ("main.cpp", "main", "cpp.g++17"),
                ("wrong.cpp", "wrong-answer", "cpp.g++17"),
            ],
        ),
    )
    _statement(root, legend="Find the hidden number.")
    return root


def subtasks(base: Path) -> Path:
    """IOI-style: samples (0 pts), group 1 small (30), group 2 large (70, needs 1)."""
    root = base / "subtasks"
    _common(root, "ncmp")
    small = [("3\n1 2 3\n", "6\n"), ("5\n1 1 1 1 1\n", "5\n")]
    big_n = 60000
    big = [(f"{big_n}\n" + " ".join(["1"] * big_n) + "\n", f"{big_n}\n")] * 2
    cases = [("3\n1 2 3\n", "6\n"), *small, *big]
    for i, (inp, ans) in enumerate(cases, 1):
        _write(root / f"tests/{i:02d}", inp)
        _write(root / f"tests/{i:02d}.a", ans)
    _write(root / "solutions/fast.cpp", SUM_FAST)
    _write(root / "solutions/slow.cpp", SUM_SLOW)
    tests = [
        {"sample": True, "group": "0", "points": 0},
        {"group": "1", "points": 15},
        {"group": "1", "points": 15},
        {"group": "2", "points": 35},
        {"group": "2", "points": 35},
    ]
    groups = [
        {"name": "0", "policy": "each-test", "points": 0},
        {"name": "1", "policy": "complete-group", "deps": ["0"]},
        {"name": "2", "policy": "complete-group", "deps": ["1"]},
    ]
    _write(
        root / "problem.xml",
        _problem_xml(
            "subtasks",
            "Sum",
            tests,
            groups=groups,
            time_limit=500,
            validator=False,
            solutions=[
                ("fast.cpp", "main", "cpp.g++17"),
                ("slow.cpp", "time-limit-exceeded", "cpp.g++17"),
            ],
        ),
    )
    _statement(root, legend="Sum the array.")
    return root


def file_io(base: Path) -> Path:
    root = base / "fileio"
    _common(root, "wcmp")
    _write(root / "tests/01", "hello\n")
    _write(root / "tests/01.a", "hello\n")
    _write(
        root / "solutions/main.cpp",
        '#include <fstream>\n#include <string>\nint main(){std::ifstream in("input.txt");std::ofstream out("output.txt");'
        "std::string s;in>>s;out<<s<<'\\n';}\n",
    )
    _write(
        root / "problem.xml",
        _problem_xml(
            "fileio",
            "File IO",
            [{"sample": True}],
            validator=False,
            input_file="input.txt",
            output_file="output.txt",
            solutions=[("main.cpp", "main", "cpp.g++17")],
        ),
    )
    _statement(root, legend="Echo.")
    return root


def zip_dir(root: Path, target: Path) -> Path:
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(root).as_posix())
    return target
