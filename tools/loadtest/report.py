"""The results page, written only from what a run measured. A number that was not measured is
said to be not measured, never guessed, and a run that may not be published never reaches the
published page: it is written only as a diagnostic, under a heading that says so."""

from collections.abc import Sequence

from tools.loadtest.measure import DurabilityA, DurabilityB, Load, Results, Times

TARGET_PLATFORM = "railway"
TARGET_NOTES = 100_000
TARGET_CALLERS = 200
TARGET_PROCESSORS = 8.0
TARGET_MEMORY_BYTES = (7.5e9, 8.7e9)
"""8 GB, whether a host counts it in powers of ten or of two."""
SEARCH_P95 = 0.5
SAVE_P95 = 1.0
NOT_MEASURED = "not measured"
DIAGNOSTIC = "# Diagnostic: not for publishing\n"


def broken(results: Results) -> list[str]:
    """Each reason the run may not be published. None means it may."""
    found: list[str] = []
    if not results.complete:
        found.append("the run did not finish every part it was asked for")
    a, b = results.durability_a, results.durability_b
    found += results.unmeasured
    if a is None and results.durability_asked:
        found.append("durability A did not run")
    if b is None and results.durability_asked:
        found.append("durability B did not run")
    found += [f"durability A: {problem}" for problem in ([] if a is None else _problems_a(a))]
    found += [f"durability B: {problem}" for problem in ([] if b is None else _problems_b(b))]
    return found + (_failed_calls(results) if results.strict else [])


def _failed_calls(results: Results) -> list[str]:
    found = [
        f"{load.callers} callers, {load.pace}: {sum(load.failures.values())} calls failed"
        for load in results.loads
        if load.failures
    ]
    a = results.durability_a
    if a is not None and a.failed_after_restart:
        found.append(f"durability A: {a.failed_after_restart} calls failed after the restart")
    return found


def _problems_a(a: DurabilityA) -> list[str]:
    found = a.kill.problems(disk="same")
    if not a.store.whole:
        found.append(f"the store is damaged: {a.store.integrity}, opens {a.store.opens}")
    if a.store.checked != a.confirmed:
        found.append(f"only {a.store.checked} of {a.confirmed} confirmed saves were checked")
    if a.store.missing:
        found.append(f"{len(a.store.missing)} confirmed saves missing after a restart")
    return found


def _problems_b(b: DurabilityB) -> list[str]:
    found = [] if b.kill is None else b.kill.problems(disk="new")
    if not b.replaced.seen:
        held = "not known" if b.replaced.held_off is None else b.replaced.held_off
        found.append(
            "the new disk was not seen to be made cleanly (same address "
            + f"{b.replaced.same_address}, old server held off {held}, new disk "
            + f"{b.replaced.fresh}, marked {b.replaced.owned}, waiting {b.replaced.standby}, "
            + f"restore {b.replaced.restored})"
        )
    if not b.established:
        found.append(
            "the backup was not shown to hold any confirmed save before the kill: "
            + (b.probe.failed or f"0 of {b.probe.asked} found")
        )
    if b.store is not None and not b.store.whole:
        found.append(f"the restored store is damaged: {b.store.integrity}, opens {b.store.opens}")
    if b.store is not None and b.store.checked != b.confirmed:
        found.append(f"only {b.store.checked} of {b.confirmed} confirmed saves were checked")
    if b.missing_probe_held:
        found.append(f"{len(b.missing_probe_held)} saves missing that the backup was shown to hold")
    return found


def page(runs: Sequence[Results], *, diagnostic: bool = False) -> str:
    """The page. Without `diagnostic`, every run must be publishable: `broken` finds nothing."""
    barred = [problem for results in runs for problem in broken(results)]
    if barred and not diagnostic:
        raise ValueError("not publishable: " + "; ".join(barred))
    parts = [
        DIAGNOSTIC if diagnostic else "# Load test results\n",
        "Written by `python -m tools.loadtest report` from the runs below, and from nothing else. "
        + "[How the test works](load-test.md).\n",
    ]
    for results in runs:
        parts.extend(_run(results, diagnostic=diagnostic))
    return "\n".join(parts)


def _run(results: Results, *, diagnostic: bool) -> list[str]:
    lines = _header(results)
    if diagnostic:
        lines += ["", "Why it may not be published:", ""]
        lines += [f"- {problem}" for problem in broken(results)] or ["- nothing: it may be"]
    lines += ["", *_target(results), "", *_loads(results.loads), "", *_durability(results)]
    if results.loads and all(load.mode == "local" for load in results.loads):
        lines += ["", "Search by meaning was not measured in this run: every search was by word."]
    return [*lines, ""]


def _header(results: Results) -> list[str]:
    facts = results.facts
    server = facts.server
    client = facts.client
    given = (
        "nothing set by the run"
        if facts.processors_given is None
        else f"{facts.processors_given:g} processors and {facts.memory_given} of memory"
    )
    image = f"`{facts.image}`" + (f", id `{facts.image_id}`" if facts.image_id else "")
    cost = NOT_MEASURED if facts.cost_usd is None else f"{facts.cost_usd:.2f} US dollars, as billed"
    lines = [
        f"## {facts.date}, version {facts.version}, on {facts.platform}\n",
        f"- Command: `{facts.command}`",
        f"- Driven by commit `{facts.driver_commit}` of this repository",
        f"- Server image: {image}",
        f"- Server limits, as its container read them: {_processors(server.get('processor_limit'))}"
        + f" and {_bytes(server.get('memory_limit_bytes'))} of memory; given: {given}; "
        + f"on {server.get('processor_model')}",
        f"- Callers: on {client.get('processor_model')}, {client.get('processors')} processors, "
        + f"{_bytes(client.get('memory_bytes'))} of memory, {client.get('system')}",
        f"- Cost: {cost}",
    ]
    if facts.same_computer:
        lines.append(
            "- The callers and the server ran on the same computer, so they shared its processors "
            + "and no real network was crossed."
        )
    elif facts.same_computer is None:
        lines.append("- Whether the callers and the server shared a computer was not measured.")
    return lines


def eligible(results: Results) -> str | None:
    """Why the run's server is not the target's, or None when it is: the platform, and the limits
    its container measured, not what anyone asked for."""
    server = results.facts.server
    if results.facts.platform != TARGET_PLATFORM:
        return f"it ran on {results.facts.platform}, not {TARGET_PLATFORM}"
    processors = server.get("processor_limit")
    memory = server.get("memory_limit_bytes")
    if processors != TARGET_PROCESSORS:
        return f"its server had {_processors(processors)}, not {TARGET_PROCESSORS:g}"
    low, high = TARGET_MEMORY_BYTES
    if not isinstance(memory, int | float) or not low <= memory <= high:
        return f"its server had {_bytes(memory)} of memory, not 8 GB"
    return None


def _target(results: Results) -> list[str]:
    why_not = eligible(results)
    match = next(
        (
            load
            for load in results.loads
            if why_not is None
            and load.seeded == load.notes == TARGET_NOTES
            and load.callers == TARGET_CALLERS
            and load.pace == "normal"
        ),
        None,
    )
    a = results.durability_a
    rows = [
        "### Target\n",
        f"{TARGET_CALLERS} people at a normal pace over {TARGET_NOTES:,} notes, on {TARGET_PLATFORM}"
        + f" with {TARGET_PROCESSORS:g} processors and 8 GB.\n",
    ]
    if why_not is not None:
        return [*rows, f"Not judged: {why_not}."]
    return [
        *rows,
        "| Goal | Result |",
        "| --- | --- |",
        _goal(
            f"95 of 100 searches within {SEARCH_P95:g} s", match, kind="search", limit=SEARCH_P95
        ),
        _goal(f"95 of 100 saves within {SAVE_P95:g} s", match, kind="save", limit=SAVE_P95),
        "| No failed call | "
        + (NOT_MEASURED if match is None else _met(_failed(match), met=not match.failures))
        + " |",
        "| No confirmed save missing after a restart | "
        + (
            NOT_MEASURED
            if a is None or match is None
            else f"{NOT_MEASURED} over {TARGET_NOTES:,} notes: A ran over {a.notes:,}"
            if not a.seeded == a.notes == TARGET_NOTES
            else _met(f"{len(a.store.missing)} of {a.confirmed} missing", met=not _problems_a(a))
        )
        + " |",
    ]


def _goal(goal: str, load: Load | None, *, kind: str, limit: float) -> str:
    found = None if load is None else load.kinds.get(kind)
    if found is None or found.p95 is None:
        return f"| {goal} | {NOT_MEASURED} |"
    return f"| {goal} | {_met(f'95th percentile {found.p95:.3f} s', met=found.p95 <= limit)} |"


def _met(measured: str, *, met: bool) -> str:
    return f"{'met' if met else 'missed'}: {measured}"


def _failed(load: Load) -> str:
    total = sum(times.calls for times in load.kinds.values())
    return f"{sum(load.failures.values())} of {total} calls failed"


def _loads(loads: Sequence[Load]) -> list[str]:
    if not loads:
        return ["### Load\n", f"Load was {NOT_MEASURED}."]
    rows = [
        "### Load\n",
        "Notes are those in the store when the load began. Typical is the median and p95 the 95th "
        + "percentile of the calls that succeeded, in seconds. Calls/s counts calls that ended in "
        + "the load's time; late ones ended after it. Processors, memory, disk and store are the "
        + "server container's own.\n",
        "| Notes | Callers | Pace | Calls/s | Late / missed turns | Search typical / p95 "
        + "| Read typical / p95 | Save typical / p95 | Failed | Processors mean / peak "
        + "| Memory peak | Disk read / written | Store | Network in / out | Callers' processor time |",
        "| " + " | ".join(["---"] * 15) + " |",
    ]
    return rows + [_row(load) for load in loads]


def _row(load: Load) -> str:
    cells = [
        f"{load.notes:,}",
        str(load.callers),
        load.pace,
        f"{load.calls_per_second:g}",
        f"{load.late} / {load.skipped}",
        _times(load.kinds.get("search")),
        _times(load.kinds.get("read")),
        _times(load.kinds.get("save")),
        _failed(load) + _reasons(load),
        *_usage(load),
        f"{load.client_processor_seconds:g} s in {load.seconds:g} s",
    ]
    return "| " + " | ".join(cells) + " |"


def _usage(load: Load) -> list[str]:
    use = load.usage
    if use is None:
        return [f"{NOT_MEASURED} ({load.usage_missing})"] * 5
    return [
        f"{_plain(use.processors_used_mean)} / {_plain(use.processors_used_peak)}",
        _bytes(use.memory_peak_bytes),
        f"{_bytes(use.disk_read_bytes)} / {_bytes(use.disk_written_bytes)}",
        _bytes(use.store_bytes),
        f"{_bytes(use.net_received_bytes)} / {_bytes(use.net_sent_bytes)}",
    ]


def _reasons(load: Load) -> str:
    if not load.failures:
        return ""
    return " (" + ", ".join(f"{name} {count}" for name, count in load.failures.items()) + ")"


def _times(found: Times | None) -> str:
    if found is None or found.typical is None or found.p95 is None:
        return NOT_MEASURED
    return f"{found.typical:.3f} / {found.p95:.3f}"


A_RESULT = "A, same-disk restart after a kill under load"
B_RESULT = "B, restore from backup onto an empty disk after a kill under load"
CAUSE_UNKNOWN = (
    "The kill was sent after a test save reported holding the store's write. The test cannot "
    + "establish what stopped that save: the server's kill, or the save alone being killed "
    + "outright in the moment before the server died."
)
"""Beside each measured durability result, whose label names only the kill under load. The checks
see a holding marker before the kill was sent, the server down within the hold window, no commit
marker and the save not found in the store checked afterwards, not what ended the save, so the
page does not claim the kill itself interrupted a save."""


def _durability(results: Results) -> list[str]:
    a, b = results.durability_a, results.durability_b
    lines = ["### Durability\n"]
    if a is None:
        lines.append(f"{A_RESULT}: {NOT_MEASURED}.")
    else:
        lines.append(
            f"{A_RESULT}, over {a.notes:,} notes: "
            + f"{len(a.store.missing)} of {a.confirmed} confirmed saves missing, "
            + f"{_looked_up(a.store.checked, a.confirmed)}. The store "
            + f"{'passed' if a.store.whole else 'failed'} SQLite's integrity check and the "
            + f"library's own opening. At the kill {a.kill.saves_open} saves were open, after "
            + f"{a.kill.confirmed_before} confirmed; {a.kill.confirmed_across} were answered as it "
            + f"began, and {a.kill.open_saves_found} unanswered ones were in the store anyway. "
            + f"From the kill to healthy again took {a.seconds_kill_to_healthy:g} s, and "
            + f"{a.confirmed_after_restart} saves were confirmed after. {CAUSE_UNKNOWN}"
        )
    lines.append("")
    if b is None or b.store is None or b.kill is None:
        refused = "" if b is None else ", as the new disk was refused"
        lines.append(f"{B_RESULT}: {NOT_MEASURED}{refused}.")
    else:
        before = (
            "none answered before the kill"
            if b.missing_seconds_before_kill is None
            else f"those answered before the kill from {b.missing_seconds_before_kill:g} s before "
            + f"it on, {b.holes} of them older than a save it kept"
        )
        lost = (
            "none was missing"
            if not b.store.missing
            else f"{len(b.store.missing)} were missing: {before}, and {b.missing_across} answered "
            + "after it began"
        )
        probe = (
            f"failed: {b.probe.failed}"
            if b.probe.failed
            else f"held {len(b.probe.held)} of the {b.probe.asked} saves confirmed before it"
        )
        lines.append(
            f"{B_RESULT}: the restored "
            + f"store {'passed' if b.store.whole else 'failed'} SQLite's integrity check and the "
            + f"library's own opening. Of {b.confirmed} confirmed saves, "
            + f"{_looked_up(b.store.checked, b.confirmed)}, {lost}. "
            + f"A restore during the run, {b.probe.began:g} s in, {probe}; "
            + f"{len(b.missing_probe_held)} of those are missing now. "
            + f"At the kill {b.kill.saves_open} saves were open. "
            + f"The restore took {b.restore_seconds:g} s. {CAUSE_UNKNOWN}"
        )
    return lines


def _looked_up(checked: int, confirmed: int) -> str:
    return f"all {checked} looked up" if checked == confirmed else f"{checked} looked up"


def _plain(value: float | None) -> str:
    return NOT_MEASURED if value is None else f"{value:g}"


def _processors(value: object) -> str:
    return (
        f"{value:g} processors"
        if isinstance(value, int | float)
        else "no processor limit it could read"
    )


def _bytes(value: object) -> str:
    if not isinstance(value, int | float):
        return NOT_MEASURED
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return NOT_MEASURED
