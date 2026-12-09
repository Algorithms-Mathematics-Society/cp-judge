# AMS Access: CP contests (Polygon + testlib), end to end plan

Status: plan, 9 December 2026. Owner: aezyus.
Goal: a Codeforces-like competitive programming experience on AMS Access, with our own
problem authoring (Polygon-compatible), our own judging fleet, and contest, problemset,
standings and rating surfaces. Team and C++ project contests (cxxprobe) stay exactly as
they are; CP is a new contest kind next to them.

Defaults chosen where the earlier questions were left open (change any of these before Phase 1 starts):

| Question | Default | Why |
|---|---|---|
| Authoring first or import first | Polygon package import first, AMS Workshop authoring in Phase 4 | Setters already know Polygon; import gives us real problems in weeks, and the Workshop later writes the same package format |
| Scoring | ICPC and IOI (subtask groups), chosen per contest | ICPC for open rounds, IOI for school and selection rounds |
| Languages | C++20 (g++ 13), C++17, C (gcc), Python 3.12, PyPy 3, Java 21 | Covers almost all CP traffic; Kotlin, Rust and Go are later, one toolchain image each |
| Interactive problems | Phase 2 | Needs the two-process pipe runner; not needed for the first round |

---

## 1. Why a new worker, not cxxprobe-worker

cxxprobe is a C++ project judge: one compiler block, GTest behaviour checks, multi-file
team projects, benchmark and stress jobs. CP judging differs on every axis:

| | cxxprobe | CP judge |
|---|---|---|
| Unit of work | Project build plus behaviour tests | One source file vs N test files |
| Languages | C++ only | Six or more, each a pinned toolchain |
| Checking | GTest, diff | testlib checker `checker in out ans`, exit codes 0/1/2/3/7 |
| Interaction | None | Interactor wired to the solution through pipes |
| Scoring | Points per check | ICPC verdict or IOI group points |
| Throughput shape | Few heavy jobs | Many light jobs, bursty at contest end |
| Timing | Benchmarks on isolated CPUs | Per-test CPU time against a strict TL, one test per pinned core |

Sharing the queue would let a slow project build starve a contest's last ten minutes, and
the result contract is different. So: a separate repository, a separate queue, a separate
autoscaling group. We reuse ams-api's job, outbox, lease, heartbeat, reap and result
upload pattern, not its worker code.

## 2. Components

```
                 ┌──────────────── ams-access (Tauri desktop, proctored) ───────────────┐
                 │  CP contest UI: problems, editor, submit, my submissions, standings   │
                 └───────────────┬───────────────────────────────────────────────────────┘
 amsaccess (web admin)           │ HTTPS (participant token)
 Workshop, packages, contests,   │
 rejudge, clarifications ────────┼──────────────► ams-api (FastAPI, Postgres)
                                 │                  cp contest kind, packages, submissions,
                                 │                  scoreboard, rating, outbox → SQS
                                 │                         │                 │
                                 │              SQS cp-build queue     SQS cp-judge queue
                                 │                         │                 │
                                 │                 ┌───────▼─────────────────▼──────┐
                                 │                 │ cp-judge workers (EC2 ASG)      │
                                 │                 │ isolate + cgroup v2, toolchains │
                                 │                 └───────┬─────────────────────────┘
                                 │                         │ read/write
                                 └──────────── S3: cp-packages (immutable, content hashed)
                                               S3: cp-sources, cp-artifacts (compiled checkers)
```

Repositories:

| Repo | Change |
|---|---|
| **cp-judge** (new, must be created by an org admin, see section 12) | Worker daemon, sandbox runner, package builder, toolchain images, deploy scripts |
| **ams-api** | `cp` contest kind, package and test models, `cp_build` and `cp_judge` job types, scoring, standings, rating, problemset, routes |
| **amsaccess** | Staff surfaces: package upload, Workshop (Phase 4), contest setup, live rejudge, clarifications desk, plagiarism review |
| **ams-access** | Contestant surfaces in the desktop app: CP contest view, editor, live verdicts, standings, clarifications |
| **cxxprobe / cxxprobe-worker** | No change |

## 3. Problem packages

### 3.1 Source formats accepted

1. **Polygon full package zip** (Phase 1): `problem.xml`, `statements/`, `files/`
   (testlib.h, checker, validator, interactor sources), `solutions/`, `tests/` or generator
   scripts (`doall` / `script` in problem.xml), test groups with points and dependencies.
2. **AMS Workshop** (Phase 4): writes the same normalized manifest directly.

### 3.2 Normalized AMS package (what judges consume)

A build job turns either source into an immutable, content-addressed bundle:

```
cp-packages/<sha256>/
  manifest.json          limits, IO mode, checker/interactor ids, groups, test list with hashes
  statement/<lang>/      problem.html (KaTeX pre-rendered), images, samples
  tests/NN.in  NN.ans    every test materialized (generators already run)
  bin/checker            compiled against pinned testlib.h, linux x86_64, static
  bin/validator          kept for audit and rebuilds
  bin/interactor         when interactive
  build-report.json      validator pass per test, model solution verdicts, timings
```

manifest.json (abridged):

```json
{
  "format": "ams-cp/1",
  "time_limit_ms": 2000, "memory_limit_mb": 256, "output_limit_mb": 64,
  "io": {"mode": "stdio"},            // or {"mode":"file","input":"x.in","output":"x.out"}
  "interactive": false,
  "checker": {"kind": "testlib", "path": "bin/checker"},   // or "std:wcmp", "std:ncmp", "std:rcmp6"...
  "groups": [{"name": "1", "points": 20, "depends": [], "policy": "complete"},
             {"name": "2", "points": 80, "depends": ["1"], "policy": "complete"}],
  "tests": [{"n": 1, "group": "0", "sample": true, "in": "sha256:..", "ans": "sha256:.."}],
  "languages": {"java21": {"tl_multiplier": 2.0}, "py312": {"tl_multiplier": 3.0}}
}
```

### 3.3 Build job (`cp_build`)

Runs on the cp-judge fleet, in the same sandbox as judging:

1. Unpack, reject paths that escape, size caps (package ≤ 500 MB, single test ≤ 256 MB).
2. Compile checker, validator, interactor, generators with the pinned testlib.h.
3. Run generators per `problem.xml` script; hash every test.
4. Validate every test with the validator (and group validator flags). Any failure fails the build.
5. Run every tagged solution (main, accepted, wrong-answer, time-limit-exceeded, rejected)
   and confirm each gets its tagged verdict. Mismatch fails the build, with the table in
   build-report.json. TL headroom check: main solution must use ≤ 50 percent of TL on every test.
6. Upload the bundle; ams-api records `cp_package(sha256, status=ready)`.

Package versions never mutate. Editing a problem makes a new version; a contest pins a
version at freeze-for-contest time; rejudge on a new version is an explicit staff action.

## 4. cp-judge worker

### 4.1 Stack

- Python 3.12 daemon (mirrors cxxprobe-worker conventions so ops know it), with a small
  Rust or C helper only if isolate wrapping proves too slow.
- **isolate** (IOI sandbox, cgroup v2 mode) for every untrusted process: compile, run,
  checker, interactor, generators. Namespaces, no network, read-only toolchain mounts,
  per-box uid, `--cg-mem`, `--time`, `--wall-time`, `--processes`, `--fsize`.
- Toolchains baked into the AMI (one AMI per toolchain set version, e.g. `cp-tc-2027.1`),
  versions pinned and listed on the public "Languages" page with exact compile commands.
- One judging slot per physical core; SMT disabled or sibling left idle; turbo off; CPU
  governor `performance`. Calibrated: each instance runs a reference benchmark at boot and
  refuses work if it is more than 10 percent off the fleet baseline.

### 4.2 Job flow (`cp_judge`)

```
lease job (SQS long poll) → GET /internal/jobs/{uid} → mark claimed
fetch source + package (local LRU cache keyed by sha256, warm on contest start)
compile in isolate (compile limits: 30 s wall, 2 GB, output 1 MB captured)
   CE → report and stop
for each test in order (ICPC) or per group (IOI):
   run solution in isolate with TL × language multiplier, ML, OL
   (interactive: interactor and solution in two boxes, pipes crossed, both limited)
   run checker in isolate: checker in out ans → exit code → OK/WA/PE/FAIL + message
   stream per-test progress → POST /internal/cp/progress (batched, every 500 ms)
   ICPC: stop at first non-AC (configurable "run all tests" for upsolving)
   IOI: skip remaining tests of a group once one fails, honour group dependencies
POST result (verdict, per-test rows, time, memory, score, checker comments truncated)
heartbeat every 15 s; reaper re-queues jobs idle 120 s (CP leases are short)
```

Checker exit 3 (FAIL) or a crash in our tooling is `SE` and pages staff; the submission is
never shown as WA because of our bug.

### 4.3 Verdicts

Extend `Verdict` in ams-api with: `PE` (presentation, shown as WA unless the contest
enables PE), `ILE` (idleness, interactive), `SV` (security violation, a forbidden
syscall), `SK` (skipped, IOI dependency not met). Keep AC, WA, TLE, MLE, OLE, RE, CE, SE.

### 4.4 Capacity

- Target: a 3,000-person round, 3 hours, peak ~25 submissions per second in the last 15
  minutes, average 30 tests × 0.3 s, so ~250 cores at peak.
- c7a.4xlarge or c7i (8 physical cores, 8 slots) ASG; min 2 off-contest, scheduled scale
  out 30 minutes before start, scale on queue depth and age (target p95 verdict < 20 s).
- Spot for build jobs and upsolving queue; on-demand for live contest queue.
- Separate queues: `cp-judge-live` (contest submissions), `cp-judge-practice`
  (problemset, virtual), `cp-build`. Live always wins.

## 5. ams-api changes

### 5.1 Data model (new tables, Alembic migrations)

| Table | Key columns |
|---|---|
| `cp_problem` | org, slug, title, owner, visibility, current_version_id, tags[], difficulty |
| `cp_problem_version` | problem, number, source_kind (polygon/workshop), package_sha256, status (building/ready/failed), build_job_id, limits snapshot |
| `cp_problem_access` | problem, user, role (owner/editor/tester/viewer) |
| `cp_contest_config` | contest (1:1), scoring (icpc/ioi), penalty_minutes, freeze_minutes, languages[], show_tests (none/first-fail/all), pe_mode, allow_upsolve |
| `contest_problem` (existing) | add `cp_problem_version_id`, `label` (A, B, C), `points` |
| `submission` (existing) | add `language`, `cp_problem_version_id`, `score`, `first_failed_test`, `max_time_ms`, `max_memory_kb` |
| `submission_testcase` (existing) | reuse; add `group`, `checker_comment` (≤ 256 chars) |
| `cp_standings_snapshot` | contest, at, frozen (bool), payload jsonb (for freeze and resolver) |
| `cp_rating_change` | contest, user, old, new, rank, performance |
| `cp_hack` (Phase 3) | submission, hacker, input sha, status |
| `cp_virtual_participation` (Phase 3) | contest, user, started_at |

Existing `Clarification` and `Announcement` are reused as is.

### 5.2 Jobs

Add to `JobType`: `CP_BUILD = "cp_build"`, `CP_JUDGE = "cp_judge"`, `CP_REJUDGE` handled
as `cp_judge` with `reason=rejudge`. Route via the existing retry_dispatch outbox to the
new queues by job type. Worker auth reuses the internal token, with a separate role so a
cp worker cannot fetch cxxprobe project jobs and the reverse.

### 5.3 Routes

Participant (desktop app, participant token):
- `GET /cp/contests/{uid}` problems, limits, languages, timer, my status
- `GET /cp/contests/{uid}/problems/{label}` statement html, samples
- `POST /cp/contests/{uid}/submissions` (language, source ≤ 64 KB, idempotency key;
  rate limit 1 per 10 s per user, 5 pending max)
- `GET /cp/contests/{uid}/submissions?mine=1`, `GET /cp/submissions/{uid}` (own only during contest)
- `GET /cp/contests/{uid}/standings` (frozen view after freeze)
- `GET /cp/contests/{uid}/events` SSE: my verdict progress, announcements, clarification answers
- existing clarification routes

Staff (amsaccess):
- package upload (presigned S3 PUT) → `POST /cp/problems/{uid}/versions` → build job
- build report, test viewer, solution verdict table
- contest config, pin versions, publish
- rejudge (submission, problem, contest; dry run shows verdict diff before applying)
- freeze, unfreeze, resolver export, final standings publish
- plagiarism run (Phase 3), disqualify with reason (internal only)

Public (problemset, after contest, Phase 3):
- `GET /problemset`, `GET /problemset/{slug}`, practice submit, status page

### 5.4 Scoring and standings

- **ICPC**: solved count, then penalty = Σ(accepted minute + penalty × prior wrong
  attempts); CE and SE do not count as attempts; first-to-solve flags.
- **IOI**: per problem the best total over submissions, or the per-group maximum across
  submissions (contest setting, default per-group max, as in IOI 2017 onward).
- Standings computed incrementally on each final verdict into Redis-less Postgres rows
  (`cp_standings_row`), cached snapshot every 5 s served to clients; the existing
  `services/scoreboard.py` pattern is extended, not replaced.
- Freeze: after freeze time participants see their own verdicts but others' cells as
  pending; staff see live. Resolver export in the ICPC CDP / ICPC Tools event-feed JSON.

### 5.5 Rating (Phase 3)

Codeforces-style Elo variant (seed-based expected rank, performance, delta with
sum-to-zero correction and the new-user inflation guard). Rated only for contests marked
rated; unrated participants and those disqualified excluded before computation. Rating
history graph on the AMS profile.

## 6. Contestant experience (ams-access desktop)

Pages inside the proctored contest shell, built on the existing Astryx and Geist design system:

1. **Contest home**: problem list (label, title, solved count, my state colour), timer,
   announcements.
2. **Problem view**: statement (KaTeX), limits, samples with copy buttons, split editor.
3. **Editor**: Monaco, language picker with exact compiler line, template per language,
   "Run on samples" (mode `run`, never counted, same sandbox) and "Submit". Local drafts
   per problem survive restarts.
4. **My submissions**: live per-test progress ("Running on test 14"), final verdict, time,
   memory, first failed test number (contest setting decides whether the input is shown;
   default: not shown during contest).
5. **Standings**: live or frozen, friends and my row pinned, ICPC or IOI layout.
6. **Clarifications**: ask per problem or general, answers and broadcasts as toasts.
7. **Custom invocation** (Phase 2): run own code on own input, same limits, rate limited.

The proctoring layer (lockdown, camera, integrity events) is reused unchanged; CP is just
another contest kind for it.

## 7. Staff experience (amsaccess)

1. **Problems**: list, upload Polygon zip, version history, build status, build report,
   tests browser, statement preview in every language, access roles.
2. **Contest builder**: pick problem versions, labels, points, scoring mode, languages,
   start, length, freeze, registration, rated flag.
3. **Live desk**: queue depth and age, per-problem verdict histogram, SE alarms, rejudge,
   clarifications inbox with canned answers, announcement composer.
4. **After contest**: final standings publish, rating apply, plagiarism report review,
   editorial attach, open to problemset.

## 8. AMS Workshop (own Polygon, Phase 4)

Browser authoring that writes the ams-cp/1 manifest plus sources:
- statement editor (Markdown + KaTeX, sample sync), multiple languages
- files: testlib.h pinned, checker (pick standard or write), validator, interactor
- generators and a test script (`gen 10 5 > $`), manual tests, groups and points
- solutions with expected verdicts, invocations matrix (every solution × every test)
- stress tester (solution A vs B on generated tests until a diff)
- review flow: setter → tester sign-off → coordinator lock, with comments per file
- version commit = new package build; diff view between versions
- export to Polygon-compatible zip, so problems can go back to Codeforces Gym

All Workshop compute (invocations, generators, stress) runs as `cp_build`-class jobs on
the practice queue, never on setters' laptops, so results match judging exactly.

## 9. Security

- Every untrusted binary (solution, checker, generator, interactor, validator) runs in
  isolate: no network namespace, read-only root, tmpfs box, process and file-size caps.
  Setter code is untrusted too.
- Workers have IAM access only to `cp-packages` (read), `cp-sources` (read),
  `cp-artifacts` (write own prefix). No access to participant data buckets, proctoring
  media, or the cxxprobe buckets.
- Sources are encrypted at rest; participants read only their own submissions during a
  contest; tests and checker comments never leak hidden test data (comments truncated,
  input never shown for hidden tests).
- Package zips are parsed with path and size guards (the same rules as
  `services/packages.py` zip handling: reject symlinks, absolute paths, `..`).
- Hidden data (tests, model solutions) is visible only to roles on `cp_problem_access`.

## 10. Observability and SLOs

- p95 submit-to-verdict < 20 s during live contests, < 60 s practice.
- SE rate < 0.1 percent; any checker FAIL pages on-call.
- Metrics: queue depth and oldest age per queue, slot utilisation, per-language compile
  time, calibration drift per instance.
- Each verdict stores worker id, AMI version, toolchain version, package sha, so any
  result is reproducible and auditable.

## 11. Phases

| Phase | Scope | Exit criteria |
|---|---|---|
| **0. Foundations** (1 week) | cp-judge repo created, isolate AMI with toolchains, calibration benchmark, ams-api job types and queues | A hello-world submission judged end to end in staging |
| **1. MVP: first CP round** (4 weeks) | Polygon import and `cp_build`, stdio and file IO, testlib checkers, six languages, ICPC scoring, desktop contest UI (problems, editor, run, submit, my submissions, standings), clarifications, staff upload and contest builder, rejudge (problem level) | A 300-person internal mock round with 6 Polygon problems; zero SE; p95 verdict < 20 s; all tagged solutions match |
| **2. Full judging** (3 weeks) | Interactive problems, IOI groups and scoring, freeze and resolver export, custom invocation, per-submission and contest rejudge with dry run, load test at 3,000 users | Load test passes at 30 submissions per second sustained for 15 minutes |
| **3. Codeforces layer** (4 weeks) | Public problemset and practice, virtual contests, rating and profiles, plagiarism (token based, staff review only), editorials, hacks (optional, after rating) | First rated public round |
| **4. AMS Workshop** (6 weeks) | Browser authoring, invocations, stress, review flow, Polygon export | One full round authored only in Workshop |

## 12. Actions needed from you

1. **Create the repo**: `Algorithms-Mathematics-Society/cp-judge` (private). My GitHub
   integration got `403 Resource not accessible by integration` when I tried to create it. After
   you create it, add it to this session and I will scaffold it (daemon, isolate runner,
   AMI build, CI).
2. **Confirm or change** the defaults table at the top (import first, ICPC + IOI, six languages).
3. **AWS**: approve a new ASG and three SQS queues in the existing account; cost
   estimate at idle (2 × c7a.2xlarge on-demand) is about 0.6 USD per hour, scaled out only
   around contests.
4. **Pick the first round date**, so Phase 1 has a fixed target.

## 13. Issues to open per repo once approved

- cp-judge: scaffold; isolate runner; toolchain AMI; package builder; judge loop;
  interactive runner; calibration; deploy scripts.
- ams-api: models and migrations; job types and queue routing; package upload and build
  callbacks; submission routes and rate limits; ICPC scoring; IOI scoring; freeze and
  resolver; SSE events; rejudge with dry run; problemset; virtual contests; rating.
- amsaccess: problem and package pages; contest builder; live desk; rejudge UI; after-contest
  flow; Workshop (epic).
- ams-access: CP contest shell; problem view and editor; run and submit; live submissions;
  standings; clarifications; custom invocation.
