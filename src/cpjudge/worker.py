"""The judging daemon.

Same contract with ams-api as cxxprobe-worker, so the API's job lifecycle,
retries, reaper and outbox apply unchanged:

* ams-api writes an ``EvaluationJob`` and sends its payload to SQS;
* a slot receives it, ``POST /workers/jobs/{uid}/claim``s it, judges it;
* the result goes to ``POST /workers/result``; only then is the message
  deleted. A lost result means a redelivery, never a lost verdict.

A failure of ours is reported with ``error`` set, which the API answers by
handing the job to a different judge (``retry_after_judge_failure``).

Queues are read in priority order: submissions first, then runs and package
builds, then rejudges, so nothing bulk can starve a live contest.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import signal
import socket
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from cpjudge import __version__, polygon
from cpjudge.build import build as build_package
from cpjudge.judge import Judge, JudgeSystemError, Options, _locked, temp_dir
from cpjudge.polygon import PackageError

log = logging.getLogger("cpjudge")

MAX_SOURCE_BYTES = 256 * 1024


@dataclass
class Config:
    api_url: str = ""
    api_key: str = ""
    queues: list[str] = field(default_factory=list)
    region: str = "ap-south-1"
    slots: int = 1
    cache_dir: Path = Path("/var/cache/cpjudge")
    pool: str = "cp"
    box_base: int = 100
    visibility_seconds: int = 300
    max_jobs: int | None = None

    @classmethod
    def from_env(cls) -> Config:
        cpus = os.cpu_count() or 2
        return cls(
            api_url=os.environ.get("CPJUDGE_API_URL", ""),
            api_key=os.environ.get("CPJUDGE_API_KEY", ""),
            queues=[q for q in os.environ.get("CPJUDGE_QUEUES", "").split(",") if q],
            region=os.environ.get("AWS_DEFAULT_REGION", "ap-south-1"),
            # One judging slot per physical core: two tests timed on sibling
            # hyperthreads slow each other down and make limits unfair.
            slots=int(os.environ.get("CPJUDGE_SLOTS") or max(1, cpus // 2)),
            cache_dir=Path(os.environ.get("CPJUDGE_CACHE_DIR", "/var/cache/cpjudge")),
            pool=os.environ.get("CPJUDGE_POOL", "cp"),
            max_jobs=int(os.environ["CPJUDGE_MAX_JOBS"])
            if os.environ.get("CPJUDGE_MAX_JOBS")
            else None,
        )


class Api:
    def __init__(self, config: Config) -> None:
        import httpx

        self._config = config
        self._client = httpx.Client(
            base_url=config.api_url.rstrip("/"),
            timeout=30,
            headers={"Authorization": f"Bearer {config.api_key}"},
        )
        self.worker_uid: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._config.api_url)

    def register(self) -> None:
        if not self.enabled:
            return
        resp = self._client.post(
            "/workers/register",
            json={
                "hostname": os.environ.get("CPJUDGE_WORKER_NAME") or f"cp-{socket.gethostname()}",
                "version": f"cp-judge {__version__}",
                "pool": self._config.pool,
            },
        )
        resp.raise_for_status()
        self.worker_uid = str(resp.json()["worker_uid"])

    def heartbeat(self, running: int) -> None:
        if not (self.enabled and self.worker_uid):
            return
        try:
            load = os.getloadavg()[0] / max(1, os.cpu_count() or 1)
            self._client.post(
                "/workers/heartbeat",
                json={
                    "worker_uid": self.worker_uid,
                    "running_jobs": running,
                    "cpu_percent": min(100, int(load * 100)),
                },
            )
        except Exception as exc:  # visibility only; never stop judging for it
            log.debug("heartbeat failed: %s", exc)

    def claim(self, job_uid: str) -> bool:
        """False when the API says the job is gone or superseded."""
        if not self.enabled:
            return True
        resp = self._client.post(f"/workers/jobs/{job_uid}/claim")
        if resp.status_code in (404, 409):
            return False
        resp.raise_for_status()
        return True

    def result(self, payload: dict[str, Any]) -> bool:
        if not self.enabled:
            log.info("result %s", json.dumps(payload)[:2000])
            return True
        try:
            resp = self._client.post(
                "/workers/result", json={**payload, "worker_uid": self.worker_uid}
            )
            if resp.status_code >= 400:
                log.error("result rejected %s: %s", resp.status_code, resp.text[:500])
                return False
            return True
        except Exception as exc:
            log.error("result failed: %s", exc)
            return False


class Storage:
    def __init__(self, region: str) -> None:
        import boto3

        self._s3 = boto3.client("s3", region_name=region)

    @staticmethod
    def _split(uri: str) -> tuple[str, str]:
        parsed = urlparse(uri)
        if parsed.scheme != "s3":
            raise ValueError(f"not an s3 uri: {uri}")
        return parsed.netloc, parsed.path.lstrip("/")

    def download(self, uri: str, target: Path) -> Path:
        if not uri.startswith("s3://"):
            shutil.copyfile(uri, target)
            return target
        bucket, key = self._split(uri)
        self._s3.download_file(bucket, key, str(target))
        return target

    def read(self, uri: str, limit: int) -> bytes:
        if not uri.startswith("s3://"):
            return Path(uri).read_bytes()[: limit + 1]
        bucket, key = self._split(uri)
        body = self._s3.get_object(Bucket=bucket, Key=key, Range=f"bytes=0-{limit}")["Body"]
        return body.read()

    def upload(self, path: Path, uri: str) -> None:
        bucket, key = self._split(uri)
        self._s3.upload_file(str(path), bucket, key)


class PackageCache:
    """Unpacked packages by content key. Versions are immutable, so an
    entry never goes stale; the oldest are evicted when the disk fills."""

    def __init__(self, root: Path, storage: Storage, max_entries: int = 200) -> None:
        self.root = root / "packages"
        self.storage = storage
        self.max_entries = max_entries

    def get(self, package_uri: str, answers_uri: str | None) -> tuple[polygon.Problem, str]:
        digest = hashlib.sha256(f"{package_uri}\n{answers_uri or ''}".encode()).hexdigest()[:32]
        entry = self.root / digest
        ready = entry / ".ready"
        if not ready.exists():
            with _locked(self.root / f".{digest}.lock"):
                if not ready.exists():
                    shutil.rmtree(entry, ignore_errors=True)
                    entry.mkdir(parents=True)
                    archive = entry / "package.zip"
                    self.storage.download(package_uri, archive)
                    pkg_root = polygon.extract(archive, entry / "pkg")
                    archive.unlink()
                    if answers_uri:
                        answers = entry / "answers.zip"
                        self.storage.download(answers_uri, answers)
                        generated = pkg_root / ".generated"
                        generated.mkdir(exist_ok=True)
                        with zipfile.ZipFile(answers) as zf:
                            for name in zf.namelist():
                                if "/" in name or ".." in name:
                                    raise PackageError(f"bad entry in answers: {name}")
                                (generated / name).write_bytes(zf.read(name))
                        answers.unlink()
                    (entry / "root").write_text(str(pkg_root.relative_to(entry)))
                    ready.write_text("ok")
                    self._evict()
        os.utime(ready)
        pkg_root = entry / (entry / "root").read_text()
        return polygon.load(pkg_root), digest

    def _evict(self) -> None:
        entries = sorted(
            (p for p in self.root.iterdir() if (p / ".ready").exists()),
            key=lambda p: (p / ".ready").stat().st_mtime,
        )
        for stale in entries[: max(0, len(entries) - self.max_entries)]:
            shutil.rmtree(stale, ignore_errors=True)


def handle(
    job: dict[str, Any], judge: Judge, cache: PackageCache, storage: Storage, work_root: Path
) -> dict[str, Any]:
    """Run one job payload and return the result body (without worker_uid)."""
    metadata = job.get("metadata") or {}
    base: dict[str, Any] = {"job_uid": job["job_id"]}
    if metadata.get("attempt_token"):
        base["attempt_token"] = metadata["attempt_token"]
    job_type = job.get("job_type", "cp_judge")
    try:
        try:
            problem, digest = cache.get(job["package_path"], job.get("answers_path"))
        except PackageError as exc:
            if job_type == "cp_build":
                return {
                    **base,
                    "verdict": "WA",
                    "build_report": {"ok": False, "errors": [str(exc)], "warnings": []},
                }
            raise JudgeSystemError(f"package unusable: {exc}") from exc
        if job_type == "cp_build":
            work = temp_dir(work_root)
            try:
                report = build_package(judge, problem, digest, work_dir=work)
                data = report.to_dict()
                if report.artifact and job.get("artifact_path"):
                    storage.upload(Path(report.artifact), job["artifact_path"])
                    data["artifact"] = job["artifact_path"]
                else:
                    data["artifact"] = None
            finally:
                shutil.rmtree(work, ignore_errors=True)
            return {**base, "verdict": "AC" if report.ok else "WA", "build_report": data}

        raw = storage.read(job["submission_path"], MAX_SOURCE_BYTES)
        if len(raw) > MAX_SOURCE_BYTES:
            result_ce = {"verdict": "CE", "compile_output": "Source is larger than 256 KB."}
            return {**base, **result_ce, "passed_count": 0, "total_count": 0, "testcases": []}
        opts = Options(
            scoring=str(metadata.get("scoring") or "icpc"),
            tests="custom"
            if job.get("custom_cases") is not None
            else str(metadata.get("tests") or "all"),
            time_limit_ms=metadata.get("time_limit_ms"),
            memory_limit_mb=metadata.get("memory_limit_mb"),
            custom_cases=job.get("custom_cases"),
        )
        result = judge.judge(
            problem,
            digest,
            raw.decode("utf-8", errors="replace"),
            str(job.get("language") or "cpp17"),
            opts,
        )
        return {**base, **result.to_payload()}
    except JudgeSystemError as exc:
        return {**base, "verdict": "SE", "error": f"judge failure: {exc}"[:2000]}
    except Exception as exc:  # anything unexpected is ours, not the candidate's
        log.exception("job %s crashed", job.get("job_id"))
        return {
            **base,
            "verdict": "SE",
            "error": f"worker crash: {type(exc).__name__}: {exc}"[:2000],
        }


class Worker:
    def __init__(self, config: Config) -> None:
        import boto3

        self.config = config
        self.sqs = boto3.client("sqs", region_name=config.region)
        self.storage = Storage(config.region)
        self.api = Api(config)
        self.cache = PackageCache(config.cache_dir, self.storage)
        self.stopping = threading.Event()
        self.running = 0
        self.done = 0
        self._lock = threading.Lock()

    def _receive(self) -> tuple[str, dict[str, Any]] | None:
        queues = self.config.queues
        for i, url in enumerate(queues):
            last = i == len(queues) - 1
            resp = self.sqs.receive_message(
                QueueUrl=url,
                MaxNumberOfMessages=1,
                WaitTimeSeconds=10 if last else 0,
                VisibilityTimeout=self.config.visibility_seconds,
            )
            for message in resp.get("Messages", []):
                return url, message
        return None

    def _keep_alive(self, url: str, receipt: str, done: threading.Event) -> None:
        while not done.wait(self.config.visibility_seconds / 3):
            try:
                self.sqs.change_message_visibility(
                    QueueUrl=url,
                    ReceiptHandle=receipt,
                    VisibilityTimeout=self.config.visibility_seconds,
                )
            except Exception as exc:
                log.warning("visibility extension failed: %s", exc)

    def _slot(self, index: int) -> None:
        judge = Judge(self.config.box_base + index * 3, self.config.cache_dir)
        work_root = self.config.cache_dir / "work"
        while not self.stopping.is_set():
            if self.config.max_jobs is not None and self.done >= self.config.max_jobs:
                self.stopping.set()
                break
            try:
                received = self._receive()
            except Exception as exc:
                log.error("receive failed: %s", exc)
                time.sleep(5)
                continue
            if received is None:
                continue
            url, message = received
            receipt = message["ReceiptHandle"]
            try:
                job = json.loads(message["Body"])
                job_uid = str(job["job_id"])
            except (ValueError, KeyError):
                log.error("dropping malformed message %s", message.get("MessageId"))
                self.sqs.delete_message(QueueUrl=url, ReceiptHandle=receipt)
                continue
            try:
                if not self.api.claim(job_uid):
                    log.info("job %s is no longer current; dropping", job_uid)
                    self.sqs.delete_message(QueueUrl=url, ReceiptHandle=receipt)
                    continue
            except Exception as exc:
                log.error("claim of %s failed: %s; releasing", job_uid, exc)
                self.sqs.change_message_visibility(
                    QueueUrl=url, ReceiptHandle=receipt, VisibilityTimeout=10
                )
                time.sleep(2)
                continue
            done = threading.Event()
            keeper = threading.Thread(
                target=self._keep_alive, args=(url, receipt, done), daemon=True
            )
            keeper.start()
            with self._lock:
                self.running += 1
            started = time.monotonic()
            try:
                payload = handle(job, judge, self.cache, self.storage, work_root)
            finally:
                done.set()
                with self._lock:
                    self.running -= 1
            log.info(
                json.dumps(
                    {
                        "event": "job.done",
                        "job": job_uid,
                        "type": job.get("job_type", "cp_judge"),
                        "verdict": payload.get("verdict"),
                        "error": payload.get("error", "")[:200],
                        "seconds": round(time.monotonic() - started, 2),
                        "slot": index,
                    }
                )
            )
            if self.api.result(payload):
                self.sqs.delete_message(QueueUrl=url, ReceiptHandle=receipt)
                self.done += 1
            # Otherwise the message reappears and the job is redone: slower,
            # but the verdict is never lost.

    def _heartbeat(self) -> None:
        while not self.stopping.wait(15):
            if not self.api.worker_uid:
                try:
                    self.api.register()
                except Exception as exc:
                    log.warning("register failed: %s", exc)
                    continue
            self.api.heartbeat(self.running)

    def run(self) -> None:
        if not self.config.queues:
            raise SystemExit("CPJUDGE_QUEUES is empty")
        try:
            self.api.register()
        except Exception as exc:
            log.warning("register failed (will retry): %s", exc)

        def stop(signum: int, _frame: Any) -> None:
            log.info("signal %s: finishing in-flight jobs", signum)
            self.stopping.set()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        threads = [
            threading.Thread(target=self._slot, args=(i,), name=f"slot-{i}")
            for i in range(self.config.slots)
        ]
        threads.append(threading.Thread(target=self._heartbeat, daemon=True))
        log.info(
            "cp-judge %s: %d slot(s), queues %s", __version__, self.config.slots, self.config.queues
        )
        for t in threads:
            t.start()
        for t in threads[:-1]:
            t.join()
        log.info("stopped after %d job(s)", self.done)
