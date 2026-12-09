"""Reading a Polygon package.

A Polygon *full* package (Package → Full, "linux" flavour) is a zip with
``problem.xml`` at its root, the tests already generated under ``tests/``,
and every source the judge needs under ``files/`` and ``solutions/``. That is
the format setters already export; nothing here asks them to learn another.

Only the ``tests`` testset is judged. Points live on tests and the scoring
policy on groups, exactly as Polygon writes them.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

MAX_PACKAGE_BYTES = 512 * 1024 * 1024
MAX_MEMBER_BYTES = 256 * 1024 * 1024
MAX_MEMBERS = 20000


class PackageError(ValueError):
    """The package is unusable. Shown to the setter as is."""


@dataclass
class Test:
    index: int
    """1-based, as Polygon numbers them and as contestants see them."""
    input_path: str
    answer_path: str
    sample: bool = False
    group: str | None = None
    points: float = 0.0
    method: str = "manual"


@dataclass
class Group:
    name: str
    points: float | None
    """Polygon's group points when given; otherwise the sum of its tests."""
    policy: str = "complete-group"
    """``complete-group`` (all or nothing) or ``each-test``."""
    feedback: str = "complete"
    dependencies: list[str] = field(default_factory=list)
    tests: list[int] = field(default_factory=list)


@dataclass
class Program:
    path: str
    language: str


@dataclass
class Solution(Program):
    tag: str = "main"
    name: str = ""


@dataclass
class Problem:
    root: Path
    short_name: str
    title: str
    time_limit_ms: int
    memory_limit_mb: int
    input_file: str
    """Empty for stdin; otherwise the file name the solution reads."""
    output_file: str
    tests: list[Test]
    groups: dict[str, Group]
    checker: Program | None
    interactor: Program | None
    validators: list[Program]
    solutions: list[Solution]
    resources: list[str]
    """Headers (testlib.h and friends) every compiled helper may include."""

    @property
    def interactive(self) -> bool:
        return self.interactor is not None

    @property
    def has_points(self) -> bool:
        return any(t.points for t in self.tests) or any(
            g.points for g in self.groups.values() if g.points
        )

    def group_max(self, group: Group) -> float:
        if group.points is not None:
            return group.points
        return sum(self.tests[i - 1].points for i in group.tests)


def _int(text: str | None, default: int = 0) -> int:
    try:
        return int(float(text)) if text is not None else default
    except ValueError:
        return default


def _float(text: str | None, default: float = 0.0) -> float:
    try:
        return float(text) if text is not None else default
    except ValueError:
        return default


def _safe_member(name: str) -> str | None:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return None
    return str(path)


def extract(data: bytes | Path, dest: Path) -> Path:
    """Unpack a package zip into ``dest`` without trusting its paths.

    Returns the package root: the directory holding ``problem.xml``, which is
    ``dest`` itself or its single top-level folder (some exports nest one).
    """
    source = data if isinstance(data, Path) else None
    if source is not None and source.stat().st_size > MAX_PACKAGE_BYTES:
        raise PackageError("package is larger than 512 MB")
    if isinstance(data, bytes) and len(data) > MAX_PACKAGE_BYTES:
        raise PackageError("package is larger than 512 MB")
    try:
        zf = zipfile.ZipFile(source if source is not None else __import__("io").BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise PackageError("not a zip file") from exc
    with zf:
        members = zf.infolist()
        if len(members) > MAX_MEMBERS:
            raise PackageError("package has too many files")
        dest.mkdir(parents=True, exist_ok=True)
        for info in members:
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise PackageError(f"package contains a symlink: {info.filename}")
            name = _safe_member(info.filename)
            if name is None:
                raise PackageError(f"unsafe path in package: {info.filename}")
            if info.file_size > MAX_MEMBER_BYTES:
                raise PackageError(f"{name} is larger than 256 MB")
            target = dest / name
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
    if (dest / "problem.xml").exists():
        return dest
    children = [c for c in dest.iterdir() if c.is_dir()]
    if len(children) == 1 and (children[0] / "problem.xml").exists():
        return children[0]
    raise PackageError(
        "problem.xml not found. Export a full package from Polygon (Package → Full, linux)."
    )


def _program(node: ET.Element | None) -> Program | None:
    if node is None:
        return None
    source = node.find("source")
    if source is None or not source.get("path"):
        return None
    return Program(path=source.get("path", ""), language=source.get("type", "cpp.g++17"))


def load(root: Path) -> Problem:
    xml_path = root / "problem.xml"
    try:
        tree = ET.parse(xml_path)
    except (ET.ParseError, OSError) as exc:
        raise PackageError(f"problem.xml is not valid XML: {exc}") from exc
    doc = tree.getroot()

    names = doc.find("names")
    title = ""
    if names is not None:
        english = [n for n in names.findall("name") if n.get("language") == "english"]
        chosen = english[0] if english else (names.find("name"))
        title = chosen.get("value", "") if chosen is not None else ""

    judging = doc.find("judging")
    if judging is None:
        raise PackageError("problem.xml has no <judging> section")
    testsets = judging.findall("testset")
    testset = next((t for t in testsets if t.get("name") == "tests"), None)
    if testset is None:
        if not testsets:
            raise PackageError("problem.xml has no testset")
        testset = testsets[0]

    time_limit_ms = _int(testset.findtext("time-limit"), 1000)
    memory_bytes = _int(testset.findtext("memory-limit"), 256 * 1024 * 1024)
    input_pattern = testset.findtext("input-path-pattern") or "tests/%02d"
    answer_pattern = testset.findtext("answer-path-pattern") or "tests/%02d.a"

    tests: list[Test] = []
    tests_node = testset.find("tests")
    for i, node in enumerate(tests_node.findall("test") if tests_node is not None else [], 1):
        tests.append(
            Test(
                index=i,
                input_path=input_pattern % i,
                answer_path=answer_pattern % i,
                sample=node.get("sample") == "true",
                group=node.get("group"),
                points=_float(node.get("points")),
                method=node.get("method", "manual"),
            )
        )
    declared = _int(testset.findtext("test-count"), len(tests))
    if declared != len(tests):
        raise PackageError(f"test-count says {declared} but {len(tests)} tests are listed")
    if not tests:
        raise PackageError("the problem has no tests")

    groups: dict[str, Group] = {}
    groups_node = testset.find("groups")
    for node in groups_node.findall("group") if groups_node is not None else []:
        name = node.get("name", "")
        deps_node = node.find("dependencies")
        groups[name] = Group(
            name=name,
            points=_float(node.get("points")) if node.get("points") is not None else None,
            policy=node.get("points-policy", "complete-group"),
            feedback=node.get("feedback-policy", "complete"),
            dependencies=[
                d.get("group", "")
                for d in (deps_node.findall("dependency") if deps_node is not None else [])
            ],
        )
    for test in tests:
        if test.group is None:
            continue
        if test.group not in groups:
            groups[test.group] = Group(name=test.group, points=None)
        groups[test.group].tests.append(test.index)
    for group in groups.values():
        unknown = [d for d in group.dependencies if d not in groups]
        if unknown:
            raise PackageError(f"group {group.name} depends on unknown group(s) {unknown}")

    files = doc.find("files")
    resources = []
    if files is not None and files.find("resources") is not None:
        resources = [f.get("path", "") for f in files.find("resources").findall("file")]

    assets = doc.find("assets")
    checker = interactor = None
    validators: list[Program] = []
    solutions: list[Solution] = []
    if assets is not None:
        checker = _program(assets.find("checker"))
        interactor = _program(assets.find("interactor"))
        vnode = assets.find("validators")
        for v in vnode.findall("validator") if vnode is not None else []:
            program = _program(v)
            if program:
                validators.append(program)
        snode = assets.find("solutions")
        for s in snode.findall("solution") if snode is not None else []:
            program = _program(s)
            if program:
                solutions.append(
                    Solution(
                        path=program.path,
                        language=program.language,
                        tag=s.get("tag", "main"),
                        name=os.path.basename(program.path),
                    )
                )
    if checker is None:
        raise PackageError("the package has no checker")

    return Problem(
        root=root,
        short_name=doc.get("short-name", root.name),
        title=title,
        time_limit_ms=time_limit_ms,
        memory_limit_mb=max(1, memory_bytes // (1024 * 1024)),
        input_file=judging.get("input-file", "") or "",
        output_file=judging.get("output-file", "") or "",
        tests=tests,
        groups=groups,
        checker=checker,
        interactor=interactor,
        validators=validators,
        solutions=solutions,
        resources=[r for r in resources if r],
    )


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
