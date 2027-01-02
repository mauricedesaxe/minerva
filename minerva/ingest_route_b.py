"""Route B: local subscription CLI processing (`codex`, `gemini`, `claude`) at $0 API LLM spend.

Only hosted subscription CLIs are permitted (never local models such as Ollama or llama.cpp).
Each job is claimed with a time-bounded lease, enriched via the selected subscription CLI,
validated with Pydantic v2, and submitted back with `Provenance(model=..., route="b")`.
"""

import json
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from returns.result import Failure, Result, Success

from minerva.captures import Provenance
from minerva.ingest_route_a import build_enrichment_prompt, parse_enrichment_json
from minerva.ingest_service import ingest_claim, ingest_submit
from minerva.ingest_store import IngestQueue
from minerva.library import Library
from minerva.serving.server_file import ServerFile
from minerva.sources import SourceDocument, SourceEnrichment

SubscriptionProvider = Literal["codex", "gemini", "claude"]
_SUBSCRIPTION_TIMEOUT_SECONDS = 180


@dataclass(frozen=True)
class CommandOutput:
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    def __call__(self, argv: Sequence[str], *, stdin_text: str, timeout: int) -> CommandOutput: ...


def default_runner(argv: Sequence[str], *, stdin_text: str, timeout: int) -> CommandOutput:
    """Run an allow-listed subscription CLI inside an empty temporary directory so untrusted
    source text cannot inspect workspace files."""
    try:
        with tempfile.TemporaryDirectory(prefix="minerva-sub-") as empty_dir:
            completed = subprocess.run(  # noqa: S603  # Fixed allow-listed subscription CLI argv, shell=False.
                list(argv),
                input=stdin_text,
                text=True,
                capture_output=True,
                timeout=timeout,
                cwd=empty_dir,
                check=False,
            )
    except FileNotFoundError:
        return CommandOutput(127, "", f"{argv[0]} is not installed or not on PATH")
    except subprocess.TimeoutExpired:
        return CommandOutput(124, "", f"{argv[0]} timed out after {timeout}s")
    except OSError as error:
        return CommandOutput(126, "", f"{argv[0]} failed to launch: {error}")
    return CommandOutput(completed.returncode, completed.stdout, completed.stderr)


def subscription_command(provider: SubscriptionProvider, prompt: str) -> tuple[list[str], str]:
    """Build `(argv, stdin_text)` with tools disabled or tightly limited and prompts on stdin."""
    if provider == "codex":
        return (
            [
                "codex",
                "exec",
                "--sandbox",
                "read-only",
                "--ephemeral",
                "--skip-git-repo-check",
                "--disable",
                "shell_tool",
                "--disable",
                "unified_exec",
                "-c",
                "mcp_servers={}",
                "-",
            ],
            prompt,
        )
    if provider == "claude":
        return (
            [
                "claude",
                "-p",
                "--output-format",
                "text",
                "--tools",
                "",
                "--strict-mcp-config",
                "--no-session-persistence",
            ],
            prompt,
        )
    return ["gemini", "-p", ""], prompt


def enrich_via_subscription(
    provider: SubscriptionProvider,
    *,
    title: str,
    body_markdown: str,
    runner: CommandRunner = default_runner,
    timeout: int = _SUBSCRIPTION_TIMEOUT_SECONDS,
) -> Result[tuple[SourceEnrichment, Provenance], str]:
    """Invoke the user's subscription CLI and parse its strict JSON enrichment output."""
    prompt = build_enrichment_prompt(title=title, body_markdown=body_markdown)
    argv, stdin_text = subscription_command(provider, prompt)
    output = runner(argv, stdin_text=stdin_text, timeout=timeout)
    if output.returncode != 0:
        detail = output.stderr.strip() or output.stdout.strip() or f"exit code {output.returncode}"
        return Failure(f"{provider} CLI failed: {detail[:300]}")
    parsed = parse_enrichment_json(output.stdout)
    if isinstance(parsed, Failure):
        return parsed
    return Success((parsed.unwrap(), Provenance(model=f"subscription-{provider}", route="b")))


def process_subscription_jobs(
    library: Library,
    data_dir: Path,
    *,
    server_file: ServerFile,
    provider: SubscriptionProvider,
    workspace: str | None = None,
    limit: int = 20,
    runner: CommandRunner = default_runner,
) -> dict[str, object]:
    """Claim and enrich up to `limit` pending Route B (`pending_mcp`) jobs via subscription CLI."""
    queue = IngestQueue(server_file)
    holder = f"cli-subscription-{provider}"
    pending = queue.list_pending(route="b", workspace=workspace, limit=limit)
    processed = 0
    failed = 0
    errors: list[str] = []

    for job in pending:
        with library.session(data_dir) as session:
            claimed = ingest_claim(
                session, queue, job_id=job.job_id, holder=holder, expected_route="b"
            )
        if isinstance(claimed, Failure):
            continue
        payload = claimed.unwrap()
        record = payload["record"]
        if not isinstance(record, dict):
            continue
        doc = SourceDocument.model_validate_json(json.dumps(record["data"]))
        enriched = enrich_via_subscription(
            provider, title=str(record["title"]), body_markdown=doc.body_markdown, runner=runner
        )
        if isinstance(enriched, Failure):
            queue.set_state(job.job_id, state="failed", reason=enriched.failure())
            failed += 1
            errors.append(f"{job.job_id}: {enriched.failure()}")
            continue
        enrichment, provenance = enriched.unwrap()
        with library.session(data_dir) as session:
            submitted = ingest_submit(
                session,
                library=library,
                queue=queue,
                job_id=job.job_id,
                holder=holder,
                record_version=job.record_version,
                enrichment=enrichment,
                provenance=provenance,
                request_key=f"sub-{provider}-{job.job_id}-v{job.record_version}",
            )
        if isinstance(submitted, Failure):
            queue.set_state(job.job_id, state="failed", reason=submitted.failure().message)
            failed += 1
            errors.append(f"{job.job_id}: {submitted.failure().message}")
        else:
            processed += 1

    return {
        "route": "b",
        "subscription": provider,
        "processed": processed,
        "failed": failed,
        "api_llm_cost_usd": "0.00",
        "errors": errors,
    }
