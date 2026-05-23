"""Phase 2 PAC1 runner.

A ThreadPool-based concurrent runner with a live progress table, per-task
traces and a final run.json. See ``pac1-py-async-run-session-brief.md``.

Architecture
------------
1. Orchestration (``main``) - env, benchmark fetch, start run, submit tasks.
2. Per-task worker (``_run_task_worker``) - owns a single trial lifecycle.
3. Progress state (``ProgressRegistry`` / ``TaskSnapshot``) - shared,
   lock-protected snapshot store.
4. Renderer (``Renderer``) - sole owner of terminal output.

Worker threads never print directly; only the renderer touches stdout while
tasks are running.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

# Load .env from this file's directory BEFORE reading any env var so that
# `uv run python main.py` just works regardless of the current shell.
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

from bitgn.harness_connect import HarnessServiceClientSync
from bitgn.harness_pb2 import (
    EndTrialRequest,
    EvalPolicy,
    GetBenchmarkRequest,
    StartRunRequest,
    StartTrialRequest,
    StatusRequest,
    SubmitRunRequest,
)
from connectrpc.errors import ConnectError

from agent import AgentRunError, AgentRunStats, run_agent

# ---------------------------------------------------------------------------
# Environment / configuration
# ---------------------------------------------------------------------------

BITGN_URL = os.getenv("BITGN_HOST") or "https://api.bitgn.com"
BITGN_API_KEY = os.getenv("BITGN_API_KEY") or ""
BENCH_ID = os.getenv("BENCH_ID") or "bitgn/pac1-dev"
MODEL_ID = os.getenv("MODEL_ID") or "gpt-4.1-2025-04-14"
BITGN_RUN_NAME = os.getenv("BITGN_RUN_NAME") or "my-agent v1"


def _positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        print(f"Warning: {name}={raw!r} is not a valid integer, using {default}")
        return default
    if value <= 0:
        print(f"Warning: {name}={raw!r} must be positive, using {default}")
        return default
    return value


MAX_CONCURRENT_TASKS = _positive_int_env("MAX_CONCURRENT_TASKS", 1)
HARNESS_TIMEOUT_MS = _positive_int_env("HARNESS_TIMEOUT_MS", 300000)
HARNESS_CONNECT_TIMEOUT_S = _positive_int_env("HARNESS_CONNECT_TIMEOUT_S", 30)
HARNESS_READ_TIMEOUT_S = _positive_int_env("HARNESS_READ_TIMEOUT_S", 300)

FORCE_LIVE_PROGRESS = bool(os.getenv("FORCE_LIVE_PROGRESS"))
LIVE_REDRAW = (
    sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
) or FORCE_LIVE_PROGRESS

CLI_RED = "\x1B[31m"
CLI_GREEN = "\x1B[32m"
CLI_CLR = "\x1B[0m"
CLI_BLUE = "\x1B[34m"
CLI_YELLOW = "\x1B[33m"

RUNS_ROOT = Path(__file__).resolve().parent / "runs"


# ---------------------------------------------------------------------------
# Layer 3: progress state
# ---------------------------------------------------------------------------


@dataclass
class TaskSnapshot:
    task_id: str
    status: str = "Not Started"  # "Not Started" | "Progress" | "Finished"
    steps: int = 0
    error_steps: int = 0
    llm_calls: int = 0
    tool_calls: int = 0
    tokens: int = 0
    llm_time_ms: int = 0
    started_monotonic: float | None = None
    finished_monotonic: float | None = None
    last_error: str | None = None
    timeout_reason: str | None = None


class ProgressRegistry:
    """Thread-safe per-task snapshot store."""

    def __init__(self) -> None:
        self._data: dict[str, TaskSnapshot] = {}
        self._lock = threading.Lock()
        self._event = threading.Event()

    def register(self, task_id: str) -> None:
        with self._lock:
            if task_id not in self._data:
                self._data[task_id] = TaskSnapshot(task_id=task_id)
        self._event.set()

    def update(self, task_id: str, **kw: Any) -> None:
        with self._lock:
            snap = self._data[task_id]
            for k, v in kw.items():
                setattr(snap, k, v)
        self._event.set()

    def snapshot(self) -> list[TaskSnapshot]:
        with self._lock:
            return [replace(snap) for snap in self._data.values()]

    def wait_for_update(self, timeout: float = 0.5) -> None:
        self._event.wait(timeout)
        self._event.clear()


# ---------------------------------------------------------------------------
# Layer 4: renderer
# ---------------------------------------------------------------------------


_COLUMNS = ("Task", "Steps", "Err", "Tools", "Tokens", "Time(s)", "LLM(s)", "Status")


def _fmt_row(values: list[str]) -> str:
    widths = [max(8, len(_COLUMNS[0])),  # Task
              5,   # Steps
              4,   # Err
              5,   # Tools
              7,   # Tokens
              8,   # Time(s)
              8,   # LLM(s)
              12]  # Status
    pieces = []
    for val, width in zip(values, widths):
        pieces.append(val.ljust(width))
    return "  ".join(pieces)


def _build_table(snapshots: list[TaskSnapshot], now: float) -> str:
    lines = [_fmt_row(list(_COLUMNS))]
    lines.append(_fmt_row(["-" * len(c) for c in _COLUMNS]))
    for snap in snapshots:
        if snap.started_monotonic is not None:
            end = snap.finished_monotonic if snap.finished_monotonic is not None else now
            wall = max(0.0, end - snap.started_monotonic)
        else:
            wall = 0.0
        llm_s = snap.llm_time_ms / 1000.0
        row = [
            snap.task_id,
            str(snap.steps),
            str(snap.error_steps),
            str(snap.tool_calls),
            str(snap.tokens),
            f"{wall:.1f}",
            f"{llm_s:.1f}",
            snap.status,
        ]
        line = _fmt_row(row)
        if snap.last_error:
            line = f"{line}  | {snap.last_error}"
        elif snap.timeout_reason:
            line = f"{line}  | timeout: {snap.timeout_reason}"
        lines.append(line)
    return "\n".join(lines)


def _summary_line(snapshots: list[TaskSnapshot]) -> str:
    total = len(snapshots)
    not_started = sum(1 for s in snapshots if s.status == "Not Started")
    in_progress = sum(1 for s in snapshots if s.status == "Progress")
    finished = sum(1 for s in snapshots if s.status == "Finished")
    return (
        f"[progress] total={total} pending={not_started} "
        f"running={in_progress} done={finished}"
    )


class Renderer(threading.Thread):
    """Owns the terminal while tasks are running."""

    def __init__(self, registry: ProgressRegistry, live_redraw: bool) -> None:
        super().__init__(name="renderer", daemon=True)
        self.registry = registry
        self.live_redraw = live_redraw
        self.stop_event = threading.Event()
        self._last_line_count = 0
        self._last_summary_ts = 0.0

    def stop(self) -> None:
        self.stop_event.set()
        # wake up the waiter immediately
        self.registry._event.set()  # type: ignore[attr-defined]

    def run(self) -> None:  # noqa: D401
        while not self.stop_event.is_set():
            self.registry.wait_for_update(timeout=0.5)
            if self.stop_event.is_set():
                break
            self._render_once()
        # final render
        self._render_once(final=True)

    def _render_once(self, final: bool = False) -> None:
        snapshots = self.registry.snapshot()
        if not snapshots:
            return
        now = time.monotonic()
        table = _build_table(snapshots, now)

        if self.live_redraw:
            out = sys.stdout
            if self._last_line_count > 0:
                out.write(f"\x1b[{self._last_line_count}F\x1b[J")
            out.write(table)
            out.write("\n")
            out.flush()
            self._last_line_count = table.count("\n") + 1
        else:
            if final:
                print(table, flush=True)
                return
            # throttle plain-text mode: one summary line every ~5s
            if now - self._last_summary_ts >= 5.0:
                print(_summary_line(snapshots), flush=True)
                self._last_summary_ts = now


# ---------------------------------------------------------------------------
# Task context and trace helpers
# ---------------------------------------------------------------------------


@dataclass
class TaskContext:
    index: int
    trial_id: str
    task_id: str
    instruction: str
    harness_url: str


def _stats_to_dict(stats: AgentRunStats | None) -> dict[str, Any] | None:
    """Summary stats for the per-task JSON file. Event transcript is excluded
    (it gets its own .trace.jsonl next to the summary)."""
    if stats is None:
        return None
    d = dataclasses.asdict(stats)
    d.pop("events", None)
    return d


def _write_task_transcript(
    run_dir: Path,
    task_id: str,
    stats: AgentRunStats | None,
) -> None:
    """Dump the per-task agent event trace as JSONL for later analysis."""
    if stats is None:
        return
    events = getattr(stats, "events", None) or []
    if not events:
        return
    out_path = run_dir / f"{task_id}.trace.jsonl"
    try:
        with out_path.open("w", encoding="utf-8") as f:
            for evt in events:
                f.write(json.dumps(evt, ensure_ascii=False))
                f.write("\n")
    except OSError as exc:  # pragma: no cover - best effort
        print(f"Warning: failed to write transcript {out_path}: {exc}")


def _sanitize_run_id(run_id: str) -> str:
    return run_id.replace("/", "_").replace("\\", "_")


def _write_task_trace(
    run_dir: Path,
    task_ctx: TaskContext,
    stats: AgentRunStats | None,
    score: float,
    score_detail: list[str],
    agent_error: str | None,
    task_error: str | None,
) -> None:
    trace = {
        "task_id": task_ctx.task_id,
        "instruction": task_ctx.instruction,
        "score": score,
        "score_detail": list(score_detail),
        "stats": _stats_to_dict(stats),
        "agent_error": agent_error,
        "task_error": task_error,
    }
    out_path = run_dir / f"{task_ctx.task_id}.json"
    try:
        out_path.write_text(json.dumps(trace, indent=2, ensure_ascii=False))
    except OSError as exc:  # pragma: no cover - best-effort
        print(f"Warning: failed to write trace {out_path}: {exc}")


# ---------------------------------------------------------------------------
# RPC helper: soft timeout override
# ---------------------------------------------------------------------------


def _rpc_call(method, request, timeout_ms: int | None = HARNESS_TIMEOUT_MS):
    """Call an RPC method, forwarding timeout_ms if supported.

    connectrpc-generated sync clients may or may not accept a timeout_ms kwarg.
    Ignore a TypeError so the code continues to work if they don't.
    """
    if timeout_ms is None:
        return method(request)
    try:
        return method(request, timeout_ms=timeout_ms)
    except TypeError:
        return method(request)


# ---------------------------------------------------------------------------
# Layer 2: per-task worker
# ---------------------------------------------------------------------------


def _run_task_worker(
    task_ctx: TaskContext,
    registry: ProgressRegistry,
    client: HarnessServiceClientSync,
    run_dir: Path,
) -> dict[str, Any]:
    registry.update(
        task_ctx.task_id,
        status="Progress",
        started_monotonic=time.monotonic(),
    )

    def cb(stats: AgentRunStats) -> None:
        registry.update(
            task_ctx.task_id,
            steps=stats.steps,
            error_steps=stats.error_steps,
            llm_calls=stats.llm_calls,
            tool_calls=stats.tool_calls,
            tokens=stats.tokens,
            llm_time_ms=stats.llm_time_ms,
            timeout_reason=stats.timeout_reason,
        )

    agent_error_str: str | None = None
    task_error_str: str | None = None
    stats: AgentRunStats | None = None

    try:
        stats = run_agent(
            MODEL_ID,
            task_ctx.harness_url,
            task_ctx.instruction,
            on_progress=cb,
            verbose=False,
        )
    except AgentRunError as exc:
        stats = exc.stats
        original = getattr(exc, "original", exc)
        agent_error_str = f"{type(original).__name__}: {original}"
        registry.update(task_ctx.task_id, last_error=agent_error_str)
    except Exception as exc:  # pragma: no cover - defensive
        agent_error_str = f"{type(exc).__name__}: {exc}"
        registry.update(task_ctx.task_id, last_error=agent_error_str)

    score: float = -1.0
    score_detail: list[str] = []
    try:
        end_result = _rpc_call(
            client.end_trial,
            EndTrialRequest(trial_id=task_ctx.trial_id),
        )
        score = end_result.score
        score_detail = list(end_result.score_detail)
    except Exception as exc:
        task_error_str = f"end_trial failed: {type(exc).__name__}: {exc}"
        registry.update(task_ctx.task_id, last_error=task_error_str)

    _write_task_trace(
        run_dir,
        task_ctx,
        stats,
        score,
        score_detail,
        agent_error_str,
        task_error_str,
    )
    _write_task_transcript(run_dir, task_ctx.task_id, stats)

    registry.update(
        task_ctx.task_id,
        status="Finished",
        finished_monotonic=time.monotonic(),
    )

    return {
        "task_id": task_ctx.task_id,
        "index": task_ctx.index,
        "instruction": task_ctx.instruction,
        "score": score,
        "score_detail": score_detail,
        "stats": _stats_to_dict(stats),
        "agent_error": agent_error_str,
        "task_error": task_error_str,
    }


# ---------------------------------------------------------------------------
# Layer 1: orchestration
# ---------------------------------------------------------------------------


def _print_header(res: Any) -> None:
    policy_name = EvalPolicy.Name(res.policy)
    print(
        f"{policy_name} benchmark: {res.benchmark_id} with {len(res.tasks)} tasks.\n"
        f"{CLI_GREEN}{res.description}{CLI_CLR}"
    )
    print(
        f"config: concurrency={MAX_CONCURRENT_TASKS} "
        f"harness_timeout_ms={HARNESS_TIMEOUT_MS} "
        f"live_redraw={LIVE_REDRAW}"
    )


def _print_final_summary(results_in_order: list[dict[str, Any]]) -> float:
    scored = [r for r in results_in_order if r["score"] >= 0]
    for r in results_in_order:
        score = r["score"]
        if score < 0:
            style = CLI_RED
            score_str = "N/A"
        else:
            style = CLI_GREEN if score == 1.0 else CLI_RED
            score_str = f"{score:0.2f}"
        line = f"{r['task_id']}: {style}{score_str}{CLI_CLR}"
        if r.get("agent_error"):
            line += f" [agent: {r['agent_error']}]"
        if r.get("task_error"):
            line += f" [task: {r['task_error']}]"
        print(line)
    if scored:
        total = sum(r["score"] for r in scored) / len(scored) * 100.0
    else:
        total = 0.0
    print(f"FINAL: {total:0.2f}%")
    return total


def main() -> None:
    task_filter = sys.argv[1:]

    client: HarnessServiceClientSync | None = None
    run = None
    run_dir: Path | None = None
    tasks: list[TaskContext] = []
    results_by_task_id: dict[str, dict[str, Any]] = {}
    registry = ProgressRegistry()
    renderer: Renderer | None = None
    res = None

    try:
        client = HarnessServiceClientSync(BITGN_URL)

        # 3. status() - best effort
        try:
            status_resp = _rpc_call(client.status, StatusRequest())
            print(f"Connecting to BitGN {status_resp}")
        except Exception as exc:
            print(f"Warning: status() failed: {type(exc).__name__}: {exc}")

        # 4. get_benchmark - fail hard
        res = _rpc_call(
            client.get_benchmark,
            GetBenchmarkRequest(benchmark_id=BENCH_ID),
        )

        _print_header(res)

        # 6. start_run - fail hard
        run = client.start_run(
            StartRunRequest(
                name=BITGN_RUN_NAME,
                benchmark_id=BENCH_ID,
                api_key=BITGN_API_KEY,
            )
        )

        try:
            # 7. start trials + build task list
            for idx, trial_id in enumerate(run.trial_ids):
                trial = _rpc_call(
                    client.start_trial,
                    StartTrialRequest(trial_id=trial_id),
                )
                if task_filter and trial.task_id not in task_filter:
                    continue
                tasks.append(
                    TaskContext(
                        index=idx,
                        trial_id=trial.trial_id,
                        task_id=trial.task_id,
                        instruction=trial.instruction,
                        harness_url=trial.harness_url,
                    )
                )

            if not tasks:
                print("No tasks matched the filter; nothing to run.")
            else:
                # 9. populate registry
                for t in tasks:
                    registry.register(t.task_id)

                # Prepare run directory now that we have a run_id
                run_dir = RUNS_ROOT / _sanitize_run_id(run.run_id)
                os.makedirs(run_dir, exist_ok=True)

                # 10. renderer
                renderer = Renderer(registry, LIVE_REDRAW)
                renderer.start()

                # 11-13. thread pool
                with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_TASKS) as pool:
                    futures: dict[Future, TaskContext] = {}
                    for t in tasks:
                        fut = pool.submit(
                            _run_task_worker, t, registry, client, run_dir
                        )
                        futures[fut] = t

                    for fut in as_completed(futures):
                        tctx = futures[fut]
                        try:
                            result = fut.result()
                        except Exception as exc:  # pragma: no cover - defensive
                            result = {
                                "task_id": tctx.task_id,
                                "index": tctx.index,
                                "instruction": tctx.instruction,
                                "score": -1.0,
                                "score_detail": [],
                                "stats": None,
                                "agent_error": f"worker crashed: {type(exc).__name__}: {exc}",
                                "task_error": None,
                            }
                        results_by_task_id[tctx.task_id] = result

                # 14. stop renderer
                renderer.stop()
                renderer.join(timeout=2.0)
                renderer = None

        finally:
            # 16. always submit the run
            try:
                if run is not None and client is not None:
                    client.submit_run(
                        SubmitRunRequest(run_id=run.run_id, force=True)
                    )
            except Exception as exc:
                print(f"Warning: submit_run failed: {type(exc).__name__}: {exc}")

    except ConnectError as exc:
        print(f"{exc.code}: {exc.message}")
        return
    except KeyboardInterrupt:
        print(f"{CLI_RED}Interrupted{CLI_CLR}")
    finally:
        if renderer is not None:
            renderer.stop()
            renderer.join(timeout=2.0)

    # 15. build final run.json and print summary
    results_in_order = sorted(
        results_by_task_id.values(), key=lambda r: r["index"]
    )

    if run is not None and tasks and run_dir is not None:
        scored = [r for r in results_in_order if r["score"] >= 0]
        if scored:
            final_score = sum(r["score"] for r in scored) / len(scored)
        else:
            final_score = 0.0

        run_json = {
            "benchmark_id": BENCH_ID,
            "run_id": run.run_id,
            "run_name": BITGN_RUN_NAME,
            "description": getattr(res, "description", "") if res else "",
            "model_id": MODEL_ID,
            "concurrency": MAX_CONCURRENT_TASKS,
            "harness_timeout_ms": HARNESS_TIMEOUT_MS,
            "live_redraw": LIVE_REDRAW,
            "task_count": len(tasks),
            "final_score": final_score,
            "tasks": results_in_order,
        }
        try:
            (run_dir / "run.json").write_text(
                json.dumps(run_json, indent=2, ensure_ascii=False)
            )
            print(f"Wrote run.json to {run_dir / 'run.json'}")
        except OSError as exc:
            print(f"Warning: failed to write run.json: {exc}")

    if results_in_order:
        _print_final_summary(results_in_order)


if __name__ == "__main__":
    main()
