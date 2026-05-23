# Technical spec: async PAC1 task runner

## Purpose

This document describes how to implement concurrent task execution for a PAC1-style benchmark runner where:

- benchmark tasks are independent
- each task runs a blocking agent loop
- the runner should show cross-task progress during execution
- traces and final reports must still be written correctly

The target reader is another competitor who wants to implement async or parallel task execution in their own PAC1 runner without first reconstructing the design from code diffs.

## Problem statement

A typical PAC1 runner starts the benchmark, iterates through tasks one by one, runs the agent for each task, ends the trial, and prints a final table.

That sequential model has three limitations:

1. It underuses available time because independent tasks are serialized.
2. It gives poor visibility during long runs because only one task is active at a time.
3. It becomes noisy if per-step logs are printed directly while multiple tasks are running.

The desired design is:

- run multiple tasks concurrently
- limit concurrency with a configurable cap
- maintain a single shared progress view
- keep final trace and score reporting deterministic

## Recommended execution model

### Use threads, not `asyncio`, for the first implementation

If the current runner already depends on blocking clients and blocking agent code, the most pragmatic design is a thread pool.

That is the right default when all of the following are true:

- benchmark RPC client is synchronous
- agent loop is synchronous
- task lifecycle is mostly I/O-bound
- rewriting the whole stack to async would be invasive

Recommended primitive:

```python
ThreadPoolExecutor(max_workers=MAX_CONCURRENT_TASKS)
```

Recommended collection pattern:

```python
for future in as_completed(futures):
    ...
```

This avoids waiting for tasks in submission order and lets the runner collect results as soon as each task finishes.

## Core architecture

The implementation should be split into four layers.

### 1. Benchmark orchestration layer

Responsibilities:

- load environment settings
- create the benchmark client
- fetch benchmark metadata
- filter tasks
- create progress state
- start worker threads
- collect completed results
- write final report

This is the top-level `main()` or equivalent entry point.

### 2. Per-task worker layer

Each task should be handled by one worker that owns the full lifecycle for that task:

1. mark task as `Progress`
2. start playground/trial
3. run the agent
4. end the trial
5. write task trace
6. mark task as `Finished`

The worker must not write directly to the live terminal table.

### 3. Progress state layer

Use a shared per-task snapshot registry, keyed by `task_id`.

Recommended fields:

- `task_id`
- `status`
- `steps`
- `error_steps`
- `tools`
- `tokens`
- `llm_time_ms`
- `started_monotonic`
- `finished_monotonic`
- `last_error`

Recommended statuses:

- `Not Started`
- `Progress`
- `Finished`

All shared writes must be protected with a `threading.Lock`.

### 4. Renderer layer

Use a single renderer thread or the main thread as the only owner of terminal redraw.

Responsibilities:

- read current progress snapshots
- build the full table
- redraw it in place if the terminal supports cursor control
- stay out of worker execution paths

## Agent integration requirements

The agent loop must expose structured progress updates.

### Minimal required agent metrics

The runner needs at least:

- step count
- error-step count
- tool call count
- total tokens
- cumulative LLM time
- elapsed wall time

### Recommended callback shape

Add an optional callback to the agent runner:

```python
def run_agent(..., on_progress: Callable[[AgentRunStats], None] | None = None, verbose: bool = True)
```

The callback should be invoked:

- after bootstrap actions
- after each LLM request
- after each tool execution
- after each error step
- at final completion

### Why `verbose=False` matters

When the runner owns a live table, direct `print(...)` calls from the agent loop will corrupt the output.

So the agent needs a quiet mode:

- `verbose=True` for single-task debugging
- `verbose=False` for concurrent benchmark runs

## Progress-table design

The cross-task table should have these columns:

- `Task`
- `Steps`
- `Error steps`
- `Tools`
- `Tokens`
- `Time (s)`
- `LLM time (s)`
- `Status`

Interpretation:

- `Steps`: agent iterations or LLM planning rounds
- `Error steps`: failed dispatches or failed execution steps
- `Tools`: actual tool invocation count
- `Tokens`: cumulative LLM token usage
- `Time (s)`: task wall-clock time since start
- `LLM time (s)`: cumulative model request time
- `Status`: lifecycle state

## Terminal behavior

### Interactive terminals

If stdout is attached to a real terminal and `TERM` is not `dumb`, it is reasonable to use ANSI redraw.

Recommended strategy:

1. render the full ASCII table as one string
2. move the cursor up by the previous table height
3. clear the old region
4. print the new table

Typical primitives:

- `\x1b[{n}F`
- `\x1b[J`

### Non-interactive output

Do not assume ANSI redraw works when:

- `sys.stdout.isatty()` is `False`
- `TERM=dumb`
- output is captured by an IDE console or pipe

In those environments, repeated redraw attempts often produce terminal spam instead of an updating table.

Recommended rule:

- enable live redraw only for interactive terminals
- disable it automatically otherwise

Optional override:

```text
FORCE_LIVE_PROGRESS=1
```

This is useful for manual experiments, but should not be the default.

### Refresh frequency

Do not redraw too aggressively.

Recommended refresh cadence:

- event-driven refresh on actual progress updates
- plus a coarse timer around `0.5` to `1.0` seconds while tasks are still running

This gives accurate timers without excessive terminal churn.

## Configuration

Recommended environment variables:

```dotenv
MAX_CONCURRENT_TASKS=4
HARNESS_TIMEOUT_MS=300000
HARNESS_CONNECT_TIMEOUT_S=30
HARNESS_READ_TIMEOUT_S=300
```

### `MAX_CONCURRENT_TASKS`

Purpose:

- cap the number of simultaneously running benchmark tasks

Validation:

- must be a positive integer
- use a safe default of `1`

### Harness timeout settings

Purpose:

- prevent slow benchmark endpoints from failing with too-short client defaults

Use explicit timeouts at two levels:

1. RPC client timeout in milliseconds
2. transport-level connect/read timeouts in seconds

Apply explicit RPC timeout overrides to:

- `status()`
- `get_benchmark()`
- `start_playground()` or equivalent
- `end_trial()`

## Network robustness requirements

### Treat `status()` as best-effort

The health probe may fail even when the real benchmark API still works.

Recommended behavior:

- call `status()` only as an informational probe
- if it fails, print a warning and continue
- do not abort the run solely because `status()` failed

### Fail hard only on required benchmark calls

Examples of required calls:

- `get_benchmark(...)`
- `start_playground(...)`
- `end_trial(...)`

If those fail for a specific task or run, record the error and continue where safe.

## Trace/report requirements

Concurrency must not break trace integrity.

### Per-task traces

Each task should still produce one final trace file after its worker finishes.

That trace should include:

- task id
- instruction
- score
- score detail
- agent stats
- agent error
- task error

### Final report

The run-level report should include:

- benchmark id
- benchmark description
- model id
- executed task count
- final score
- task summaries
- concurrency setting
- timeout setting
- whether live redraw was enabled

### Deterministic ordering

Even if task completion order is non-deterministic, the final report should be sorted by the original task order.

This is important for:

- stable diffs
- predictable reporting
- easy comparison against sequential runs

## Error handling

### Task isolation

One task failure must not block unrelated tasks.

Worker behavior should be:

- catch task-level RPC errors
- catch agent-run errors
- write the task trace anyway
- mark task status as `Finished`
- record the error string in the snapshot and trace

### Agent errors

The agent runner should raise a structured error that still carries partial stats.

That makes it possible to preserve:

- steps already completed
- tokens already used
- partial task log

without pretending the task was successful.

## Recommended implementation order

If starting from a sequential runner, implement in this order:

1. Add `MAX_CONCURRENT_TASKS` and timeout configuration.
2. Extract per-task execution into a worker function.
3. Add a progress snapshot structure and shared registry.
4. Add progress callbacks from the agent loop.
5. Replace direct worker logging with a quiet mode.
6. Add the live renderer for interactive terminals only.
7. Add report/trace metadata for concurrency and timeout settings.
8. Validate with a single task first, then with multiple tasks.

## Validation plan

### Single-task validation

Start with:

```bash
uv run python main.py t01
```

What this should validate:

- benchmark fetch works
- task startup works
- agent loop still runs
- end-trial grading still works
- final report still renders

### Multi-task validation

Then test:

```bash
uv run python main.py t01 t02 t03
```

or a small benchmark slice with `MAX_CONCURRENT_TASKS > 1`.

What this should validate:

- tasks actually overlap
- progress state updates across multiple workers
- final traces remain correct
- one task failing does not abort the others

### Non-TTY validation

Also test via:

- IDE-integrated console
- redirected output
- CI or non-interactive shell

Expected behavior:

- no repeated full-screen table spam
- runner still completes normally

## Acceptance criteria

An implementation should be considered correct when all of the following hold:

- more than one task can run concurrently
- concurrency is capped by environment configuration
- per-task progress metrics are visible during execution
- interactive terminals show one live-updating table instead of repeated rows
- non-interactive terminals do not spam redraw output
- traces are still written per task
- final report still renders and remains stable
- single-task runs still work end-to-end
- one task failing does not stop unrelated tasks from completing

## Practical conclusion

The key design decision is simple:

- workers own task execution
- the renderer owns terminal output
- the agent loop publishes structured progress
- the runner must distinguish interactive terminals from dumb output

If those boundaries are kept clean, adding async task execution to a PAC1 runner is straightforward and does not require a full async rewrite.
