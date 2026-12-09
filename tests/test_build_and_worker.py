"""Package builds, package safety, and the worker's job handling."""

from __future__ import annotations

import io
import shutil
import zipfile
from pathlib import Path

import packages
import pytest

from cpjudge import polygon
from cpjudge.build import build
from cpjudge.judge import Judge
from cpjudge.worker import PackageCache, handle

needs_isolate = pytest.mark.skipif(
    shutil.which("isolate") is None, reason="isolate is not installed"
)


@pytest.fixture(scope="module")
def judge(tmp_path_factory: pytest.TempPathFactory) -> Judge:
    return Judge(60, tmp_path_factory.mktemp("cache"))


class LocalStorage:
    """The worker's Storage, over plain paths, with uploads recorded."""

    def __init__(self) -> None:
        self.uploads: dict[str, bytes] = {}

    def download(self, uri: str, target: Path) -> Path:
        if uri in self.uploads:
            target.write_bytes(self.uploads[uri])
        else:
            shutil.copyfile(uri, target)
        return target

    def read(self, uri: str, limit: int) -> bytes:
        return Path(uri).read_bytes()[: limit + 1]

    def upload(self, path: Path, uri: str) -> None:
        self.uploads[uri] = path.read_bytes()


def test_problem_xml_is_read_faithfully(tmp_path: Path) -> None:
    problem = polygon.load(packages.subtasks(tmp_path))
    assert problem.title == "Sum"
    assert problem.time_limit_ms == 500 and problem.memory_limit_mb == 256
    assert [t.sample for t in problem.tests] == [True, False, False, False, False]
    assert problem.groups["2"].dependencies == ["1"]
    assert problem.group_max(problem.groups["1"]) == 30
    assert problem.has_points


def test_extract_refuses_path_traversal(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil", "x")
    with pytest.raises(polygon.PackageError, match="unsafe path"):
        polygon.extract(buf.getvalue(), tmp_path / "out")


def test_extract_finds_nested_root(tmp_path: Path) -> None:
    root = packages.a_plus_b(tmp_path / "src")
    archive = tmp_path / "pkg.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for path in root.rglob("*"):
            if path.is_file():
                zf.write(path, "aplusb-7$linux/" + path.relative_to(root).as_posix())
    assert (polygon.extract(archive, tmp_path / "out") / "problem.xml").exists()


def test_missing_problem_xml_explains_what_to_upload(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("statement.pdf", "x")
    with pytest.raises(polygon.PackageError, match="Package → Full"):
        polygon.extract(buf.getvalue(), tmp_path / "out")


@needs_isolate
def test_build_confirms_every_tagged_solution(judge: Judge, tmp_path: Path) -> None:
    root = packages.a_plus_b(tmp_path)
    report = build(judge, polygon.load(root), "b-aplusb", work_dir=tmp_path)
    assert report.ok, report.errors
    verdicts = {s["name"]: (s["verdict"], s["ok"]) for s in report.solutions}
    assert verdicts == {
        "main.cpp": ("AC", True),
        "wa.cpp": ("WA", True),
        "tle.cpp": ("TLE", True),
        "ok.py": ("AC", True),
        "Sum.java": ("AC", True),
    }
    assert report.samples == 1 and report.tests == 3


@needs_isolate
def test_build_catches_a_wrong_tag(judge: Judge, tmp_path: Path) -> None:
    root = packages.a_plus_b(tmp_path)
    xml = (root / "problem.xml").read_text().replace('tag="wrong-answer"', 'tag="accepted"')
    (root / "problem.xml").write_text(xml)
    report = build(judge, polygon.load(root), "b-wrongtag", work_dir=tmp_path)
    assert not report.ok
    assert any("wa.cpp is tagged accepted but got WA" in e for e in report.errors)


@needs_isolate
def test_build_rejects_invalid_test(judge: Judge, tmp_path: Path) -> None:
    root = packages.a_plus_b(tmp_path)
    (root / "tests/02").write_text("5000000000 1\n")
    report = build(judge, polygon.load(root), "b-invalid", work_dir=tmp_path)
    assert not report.ok
    assert any("test 2 fails validation" in e for e in report.errors)


@needs_isolate
def test_build_generates_missing_answers(judge: Judge, tmp_path: Path) -> None:
    root = packages.a_plus_b(tmp_path, answers=False)
    report = build(judge, polygon.load(root), "b-noans", work_dir=tmp_path)
    assert report.ok, report.errors
    assert report.answers_generated == 3
    with zipfile.ZipFile(report.artifact) as zf:
        assert zf.read("003.a").strip() == b"2000000000"


@needs_isolate
def test_worker_handles_build_then_judge(judge: Judge, tmp_path: Path) -> None:
    """The full worker path: package zip in storage, build uploads answers,
    a later judge job reads them back through the cache."""
    storage = LocalStorage()
    root = packages.a_plus_b(tmp_path / "src", answers=False)
    archive = packages.zip_dir(root, tmp_path / "aplusb.zip")
    cache = PackageCache(tmp_path / "wcache", storage)  # type: ignore[arg-type]

    built = handle(
        {
            "job_id": "11111111-1111-1111-1111-111111111111",
            "job_type": "cp_build",
            "package_path": str(archive),
            "artifact_path": "s3://bucket/answers.zip",
            "metadata": {"attempt_token": "22222222-2222-2222-2222-222222222222"},
        },
        judge,
        cache,
        storage,
        tmp_path / "work",  # type: ignore[arg-type]
    )
    assert built["verdict"] == "AC", built
    assert built["attempt_token"] == "22222222-2222-2222-2222-222222222222"
    assert built["build_report"]["artifact"] == "s3://bucket/answers.zip"
    assert "s3://bucket/answers.zip" in storage.uploads

    source = tmp_path / "sol.cpp"
    source.write_text(packages.SOLUTIONS["main.cpp"])
    judged = handle(
        {
            "job_id": "33333333-3333-3333-3333-333333333333",
            "package_path": str(archive),
            "answers_path": "s3://bucket/answers.zip",
            "submission_path": str(source),
            "language": "cpp17",
            "metadata": {"tests": "all", "scoring": "icpc"},
        },
        judge,
        cache,
        storage,
        tmp_path / "work",  # type: ignore[arg-type]
    )
    assert judged["verdict"] == "AC", judged
    assert judged["passed_count"] == 3
    assert all(t["kind"] == "io" for t in judged["testcases"])


@needs_isolate
def test_worker_reports_system_errors_not_verdicts(judge: Judge, tmp_path: Path) -> None:
    storage = LocalStorage()
    root = packages.a_plus_b(tmp_path / "src")
    (root / "files/check.cpp").write_text("this is not C++")
    archive = packages.zip_dir(root, tmp_path / "broken.zip")
    source = tmp_path / "sol.cpp"
    source.write_text(packages.SOLUTIONS["main.cpp"])
    result = handle(
        {
            "job_id": "44444444-4444-4444-4444-444444444444",
            "package_path": str(archive),
            "submission_path": str(source),
            "language": "cpp17",
            "metadata": {},
        },
        judge,
        PackageCache(tmp_path / "c2", storage),
        storage,
        tmp_path / "work",  # type: ignore[arg-type]
    )
    assert result["verdict"] == "SE"
    assert "checker does not compile" in result["error"]


def test_worker_reports_unusable_package_on_build(judge: Judge, tmp_path: Path) -> None:
    storage = LocalStorage()
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("readme.txt", "x")
    result = handle(
        {
            "job_id": "55555555-5555-5555-5555-555555555555",
            "job_type": "cp_build",
            "package_path": str(bad),
        },
        judge,
        PackageCache(tmp_path / "c3", storage),
        storage,
        tmp_path / "work",  # type: ignore[arg-type]
    )
    assert result["verdict"] == "WA"
    assert result["build_report"]["ok"] is False
