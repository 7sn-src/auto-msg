---
description: Evidence-driven performance optimization workflow (measure, profile, change one thing, re-measure)
---

Optimize: `$ARGUMENTS`

Workflow:
1. **Define the goal and baseline:** state the target (latency, throughput, CPU, memory, event-loop responsiveness, start-up time, or test/runtime speed) and measure it before changing anything. Use the harness or a small reproducible script; never optimize from intuition alone.
2. **Load the relevant skill:** `python-performance-optimization` for Python profiling; also `performance-optimization` for general methodology. Use `async-python-patterns` when the bottleneck involves the event loop or concurrency.
3. **Profile, don't guess:** for CPU use `cProfile`/`pstats`; for allocations/traffic use `tracemalloc`; for async issues check for blocking calls on the event loop, unnecessary awaits, serialization of independent I/O, or unbounded task creation. Prefer measuring on realistic inputs and note that the live app must not be run against Discord during profiling.
4. **Identify the bottleneck** with evidence (function/hot path and its share of time/memory). Propose the smallest change that targets it. Do not micro-optimize cold paths or trade readability for negligible gains; correctness, retry semantics, cancellation, rate-limit handling, and logging behaviour must not change.
5. **Change one thing at a time**, then re-measure with the same method and compare numbers in a small table (before -> after). Run targeted tests, then the full suite to prove no regressions (report the known pre-existing baseline failure separately).
6. If no meaningful improvement is found, revert your own experimental change (only if you created it in this session) and report that the cost is not worth it.
7. Document the result, measurements, and any new constraints in `.opencode/context/project-context.md` if it is a durable decision.
