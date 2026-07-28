# LemonTop — review pass changelog

## Phase-aware inference and context telemetry

- Continued tracking after prompt ingestion transitions into token generation.
- Added live generation token counts and rolling `tg_3s`/`tg` output speed.
- Added generic `PROCESSING` and explicit `CONTEXT LIMIT` activity states.
- Derived live context use from restored/created checkpoints, ingested prompt
  tokens, generated output, and reported runtime/model context sizes.
- Preferred current log-derived context over stale zero-valued aggregate stats.
- Reset throughput history at phase/task boundaries so prompt and output rates
  are not averaged together.

## Live ingestion telemetry

- Added a live `INGESTING` phase to the inference panel with processed and
  estimated total prompt tokens, progress, prompt speed, elapsed time, and ETA.
- Added Lemonade log WebSocket discovery/subscription with sequence deduplication
  and automatic reconnects.
- Added journal-tail parsing as a Linux fallback and stale-state expiration when
  completion records are unavailable.
- Added parser, collector, protocol, and headless UI regression coverage.

Third-party review of the original implementation and of `second_opinion.md`.
All items below are applied. `pytest tests/` → 4 passed.

Two names below: **A** wrote the original, **B** wrote `second_opinion.md`.

---

## Applied fixes

### 1. Zero readings were silently discarded — `collector.py`

```python
# before
snapshot.gpu_percent = _float(data.get("gpu_percent")) or snapshot.gpu_percent
# after: `is not None`, because 0.0 is a real reading
```

`or` treats `0.0` as absent, so an idle GPU kept displaying the previous value.
Reproduced: server reports `gpu_percent: 0.0`, panel keeps showing `55%`. Also
affected `npu_percent` (usually 0) and `vram_gb`. **Neither review caught this.**
Covered by `test_zero_readings_are_not_dropped`.

### 2. Pause corrupted the throughput graphs — `app.py`

`action_pause` re-renders the last snapshot, and `_render_snapshot` was appending
to `tps_history` / `gpu_history`. Every pause/resume injected a duplicate sample
into "last 60 samples". Sampling moved into `refresh_snapshot`, where fresh data
actually arrives. **Neither review caught this.** Asserted in the smoke test.

### 3. The four metric panels had no border at all — `app.py`

`Panel` never passed `classes="panel"`, so the `.panel { border: round ... }` rule
matched nothing. This is why the panel titles were hardcoded into the body text —
there was no border to put them in. Added the class; titles now use
`border_title` and the duplicated body lines are gone. `.panel:focus` was dead
for the same reason (a `Static` isn't focusable); it now targets `DataTable` and
`RichLog`, so `l` and `t` visibly move focus. **Neither review caught this**;
B's item 2.3 was circling it without finding the cause.

### 4. API prefix is cached — `collector.py` (B's 3.1, valid)

The known-good prefix is tried first; the others remain as fallback so an
upgraded server re-probes on its own. Deliberately does *not* clear the cache on
404 — a legitimately missing endpoint (`system-stats` on older builds) would
otherwise poison it every poll. Halves HTTP traffic on `/v1` servers.

### 5. Request table keeps the user's selection — `app.py` (B's 2.1, valid)

`clear()` homes the cursor. Saved and restored via `move_cursor`, clamped to
`row_count`.

### 6. Event log no longer wipes scrollback — `app.py` (B's 2.2, valid)

`log.clear()` every second made the `l` key decorative. Now appends only the
lines past the overlap with the previous batch.

B proposed "an in-memory set of seen entries" — that drops legitimately repeated
log lines, which is the failure mode that matters (losing a line is worse than
showing it twice). Implemented as a tail overlap instead; `test_event_tail`
asserts all four cases, including `["e", "e"]` surviving intact.

### 7. `journalctl` no longer spawned on non-Linux — `collector.py` (B's 1.4, valid)

`platform.system() == "Linux" and shutil.which("journalctl")`, evaluated once at
import.

### 8. Request rows: in-flight updates in place — `collector.py` (B's 1.3, partly)

Head row is replaced rather than stacked while a request is `live`, preserving
its original `observed_at`. `STATE` was hardcoded `"observed"` and now carries
`live` / `done`, so the column means something.

See "Where B was wrong" for why the severity was overstated.

### 9. Sparkline padding — `formatting.py` (B's 1.2, valid, cosmetic)

Left-padded with `─` (U+2500), a mid-height rule that reads as a ~50% sample.
Now blanks. The all-empty case still returns a full `─` rule as a placeholder.

### 10. Dead code removed

- `Snapshot.backend_version` — only ever set by `DemoCollector`. The **Build**
  row was permanently `—` against a real server. Row and field deleted. Add back
  when someone confirms the actual key name in the Lemonade payload.
- `Snapshot.prompt_tokens`, `Snapshot.raw_stats` — collected, never read.
- `RequestRecord.request_id` — never displayed; the table shows `observed_at`.
- `server_latency_ms` was overwritten by each endpoint in turn, so the **API**
  figure was `system-info` latency wearing the health label. Now health only.
- `Container` import in `app.py`.

### 11. Tests are actually collectable — `tests/test_smoke.py`

The entry point was `smoke()`, not `test_smoke()`, so `pytest` collected zero
tests while reporting success. Renamed, plus three regression tests for the bugs
above.

### 12. Correct Lemonade systemd unit default — `config.py`

The Linux package runs Lemonade as `lemond.service`, not `lemonade-server`.
The previous default therefore returned `-- No entries --` even while Lemonade
was active. The Events / Journal panel now follows `lemond.service` by default.

### 13. Compact responsive dashboard layout — `app.py`

Inference now uses its wide panel as two columns instead of leaving the right
half empty. CPU, RAM, swap, GPU, GTT, and VRAM bars render on consistent
standalone lines so narrow panels cannot wrap them out of alignment. Metric rows
have compact fixed heights, while Events / Journal receives the remaining
vertical space for useful scrollback.

### 14. Complete light-theme support — `app.py`

The dashboard previously hardcoded dark backgrounds and Rich text colors, so
Textual's light themes changed only part of the interface. Screen, panel, table,
log, header, focus, and footer colors now follow the active theme. Rich markup
uses a contrast-checked semantic palette and refreshes immediately when the
theme changes, even while metrics are paused. Automated coverage exercises all
built-in Textual themes.

---

## Not applied, deliberately

**B's 1.1 — sparkline "glitched quadrant character". Rejected; the fix is a
regression.** I dumped the codepoints: `formatting.py:38` is `U+2581`–`U+2588`,
the correct eighth-block ramp. Nothing is wrong with it. The proposed
`" ▂▃▄▅▆▇█"` deletes the lowest bar, so minimum samples render blank — and blank
is already the `None` sentinel three lines up, making "no data" and "lowest
value" indistinguishable. This was a font rendering artifact in B's editor.

**B's 3.2 — concurrent HTTP. Rejected on its premise.** `collect()` runs inside
`asyncio.to_thread`, so it never touches the event loop; the `self.refreshing`
guard skipping a cycle is correct backpressure, not a defect. Four localhost
requests do not need a `ThreadPoolExecutor`. Fix #4 addresses the real latency.

**B's 3.3 — multi-GPU. Not a flaw; a scope decision.** Aggregating utilization
across cards produces a meaningless number. If it's ever needed the answer is a
`--card N` flag, not aggregation. Documented under README limitations instead.

**Identical-consecutive-request collapse.** `/stats` has no request id, so two
identical back-to-back requests are genuinely indistinguishable from no new
request. Not fixable client-side; marked with a `ponytail:` comment and
documented in the README.

**Duplicate file.** `second_opinion` and `second_opinion.md` are byte-identical.
Left in place — your call which to delete.

---

## Notes for next time

**For A.** The architecture is good — `_dig`'s tolerance for a version-varying
API, `—` everywhere instead of fabricated zeros, read-only by construction. The
recurring theme in the actual bugs is **`or` as a null-coalescing operator**.
It's wrong wherever `0`, `0.0`, or `""` is a legitimate value, which in a metrics
tool is most places. `x if x is not None else y` is the version that doesn't lie.
Second theme: three fields the demo collector populates and the live collector
never does. Demo data that can't occur in production hides dead code — worth
keeping the demo honest about which fields are real.

**For B.** Six of ten findings were valid and two of them (the log wipe and the
cursor reset) were the most user-visible bugs in the app. Good catches. Three
notes:

1. **Verify before writing.** 1.1 was a font problem reported as a data problem,
   and the suggested fix would have shipped a real bug. `[hex(ord(c)) for c in s]`
   would have taken ten seconds and turned that item into nothing.
2. **Check where code runs before calling it blocking.** 3.2's severity depended
   on `collect()` being on the event loop; it's in a worker thread, five lines
   from the call site.
3. **Proposed fixes deserve the same scrutiny as the bugs.** The "set of seen
   entries" in 2.2 has the same class of defect as the code it replaces.

The report was also strongest where it was most concrete (line numbers,
quoted code) and weakest where it estimated impact ("up to 3.2s", "within 8
seconds") without having run anything. Measured claims or no claims.

---

## Environment note

`psutil`, `textual`, `pytest`, and `ruff` were installed into the system Python
to run the suite — the repo has no `.venv`. Create one per the README if you'd
rather keep that clean.
