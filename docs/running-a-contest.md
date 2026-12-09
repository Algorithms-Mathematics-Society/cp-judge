# Running a Polygon contest on AMS Access

The operator's guide: from a problem on Polygon to a finished round. For how the
pieces fit together, see [plan.md](plan.md).

## 1. Prepare each problem on Polygon

- Checker, validator, tests, and at least one solution tagged **main** (and ideally
  wrong solutions tagged WA, TLE and so on; they are re-run as a self-check).
- Interactive problems: an interactor in the package. Nothing else to configure.
- IOI-style problems: test groups with points, and `points-policy="complete-group"`
  for subtasks. Group dependencies are honoured.
- Statement in Polygon's LaTeX. `\includegraphics{figure.png}` images are carried
  over and shown in the proctor: up to 32 images, 5 MB each.
- Build the package, then download **Package > Full (linux)**. Other exports
  (Standard, Windows) do not carry generated tests and are refused with that
  message.

## 2. Upload

Admin site, Problems, the problem, **Upload version**, choose the zip.

- Up to 256 MB. Zips over 4 MB go straight to storage with a progress bar and skip
  the in-browser preview; the facts appear once uploaded.
- The version shows **Verifying**. A judge host compiles checker, interactor and
  every tagged solution, generates the answer files, and checks each solution gets
  the verdict its tag promises. This needs a judge host running (see 4); with the
  fleet at zero it waits in the queue.
- **Verified**: ready. **Failed**: open the report; it names the solution and test
  that disagreed. Fix on Polygon and upload a new version, or press **Re-verify**
  if the failure was the host's.
- Open **Preview** to read the statement exactly as candidates will, images
  included.

A version that failed verification cannot be added to a contest, and a candidate
cannot submit to one that is still verifying.

## 3. Create the contest

Admin site, Contests, **New contest**:

| Setting | Meaning |
|---|---|
| Format **AMS** | The existing AMS scoring. |
| Format **ICPC** | Solved count, then penalty: minutes to AC plus *penalty minutes* (default 20) per earlier wrong attempt. Compile errors cost nothing. |
| Format **IOI** | Sum of the best score per problem (subtask points, scaled to the problem's score in this contest); ties by time of the last improvement. |
| Languages | Any of C++17, C++20, C++23, C17, Python 3.12, PyPy 3, Java 21. Empty means all. |

Time limits scale per language: Python x3, PyPy x2, Java x1.5, C and C++ x1. The
statement shows each language's own limit, so candidates read the real number.

The format and languages can be changed from the contest console; changing them on
a running contest asks for confirmation, and the scoreboard recomputes.

## 4. On the day

The judge hosts are the shared `ams-judge` fleet; every host runs both cxxprobe and
cp-judge (one cp slot per 2 vCPU). The controller sizes it from the backlog of the
`submission-*` and `cp-*` queues.

Before the round:

1. Raise the floor so hosts are warm before the first submit (a cold host takes about
   six minutes to install everything): set `JUDGE_MIN_INSTANCES` for the controller,
   or `python deploy/judge_fleet.py scale` with it set, in cxxprobe-worker.
2. `python deploy/judge_fleet.py status`: hosts up, `cp-submit` and `cp-evaluation`
   at zero.
3. Submit the main solution to every problem from a test candidate. Expect AC within
   a few seconds.

During the round, `status` shows the backlog per queue. A host that fails a job
hands it to another (three attempts) before the candidate sees an error.

After the round, set the floor back to 0. The controller drains to zero on its
own; check `status` shows no hosts.

## What candidates see

- The statement with images, samples, and a **Judging** section: input and output
  (standard streams or the named files), the time limit for each allowed language,
  the subtask table for IOI problems, and on interactive problems a reminder to
  flush after every line.
- **Run** judges the sample tests and shows their output; **custom input** runs
  their own cases (on an interactive problem the input goes to the interactor).
- A submission shows the verdict and the first failing test, as in
  "Wrong answer on test 7", and on IOI problems the points earned. Checker comments
  are shown on sample tests only, never on hidden ones.

## Troubleshooting

| Symptom | Look at |
|---|---|
| Version stuck on Verifying | No judge host up, or `cp-evaluation` backlog. Scale up; the build runs when a host takes it. |
| Every submission SE | A host's sandbox. `/var/log/cp-judge-setup.log` and `journalctl -u cpjudge` on the host; `cpjudge doctor` re-runs the self-test. The job retries elsewhere meanwhile. |
| A language missing in the editor | The contest's language list. |
| Idleness limit exceeded on an interactive problem | The solution did not flush. |
