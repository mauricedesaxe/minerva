"""Tests for server-side connector sealing, Route A (Gemini & OpenAI-compatible under DailyBudget),
Route B (MCP tools + subscription CLI hook), and CLI `minerva ingest` commands."""

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest
from returns.result import Failure

from minerva.cli import main
from minerva.environment import IngestSettings
from minerva.ingest_route_a import process_route_a_jobs
from minerva.ingest_route_b import (
    CommandOutput,
    process_subscription_jobs,
    subscription_command,
)
from minerva.ingest_service import ingest_claim, ingest_save
from minerva.ingest_store import ConnectorStore, IngestQueue, seal_credentials, unseal_credentials
from minerva.library import Library
from minerva.serving.server_file import beside
from minerva.serving.spending import DailyBudget
from minerva.sources import SOURCE, SourceDocument
from minerva.store_records import get
from tests.served import serving, token_for

LIBRARY = Library()


@dataclass
class _FakeResponse:
    status_code: int
    payload: object

    def json(self) -> object:
        return self.payload


def test_aes_gcm_sealing_and_connector_store(tmp_path: Path) -> None:
    key = os.urandom(32)
    store = ConnectorStore(beside(tmp_path, LIBRARY.db_file))
    saved = store.save(
        connector_id="notion-main",
        provider="notion",
        workspace="team",
        seal_key=key,
        credentials={"access_token": f"ntn-{os.urandom(8).hex()}"},
        sync_cursor="cursor-0",
    ).unwrap()
    assert saved.id == "notion-main"
    assert saved.sync_cursor == "cursor-0"

    creds = store.read_credentials("notion-main", seal_key=key).unwrap()
    assert str(creds["access_token"]).startswith("ntn-")

    wrong = store.read_credentials("notion-main", seal_key=os.urandom(32))
    assert isinstance(wrong, Failure)

    blob = seal_credentials(
        key,
        connector_id="c1",
        provider="notion",
        workspace="team",
        credentials={"k": "v"},
    ).unwrap()
    tampered = unseal_credentials(
        key, connector_id="c2", provider="notion", workspace="team", blob=blob
    )
    assert isinstance(tampered, Failure)

    assert store.update_cursor("notion-main", "cursor-1") is True
    got = store.get("notion-main")
    assert got is not None and got.sync_cursor == "cursor-1"
    assert len(store.list_all(workspace="team")) == 1
    assert store.delete("notion-main") is True


def test_route_a_gemini_over_cap_pause_and_resume_plus_transient_retry(tmp_path: Path) -> None:
    server_file = beside(tmp_path, LIBRARY.db_file)
    queue = IngestQueue(server_file)
    with LIBRARY.session(tmp_path) as session:
        _ = ingest_save(
            session,
            library=LIBRARY,
            queue=queue,
            workspace="team",
            title="Design Spec",
            document=SourceDocument(
                provider="notion",
                external_id="p1",
                source_revision="rev-1",
                body_markdown="Minerva keeps SQLite portable.",
            ),
            request_key="k1",
            route="a",
        ).unwrap()
        _ = ingest_save(
            session,
            library=LIBRARY,
            queue=queue,
            workspace="team",
            title="Second Spec",
            document=SourceDocument(
                provider="notion",
                external_id="p2",
                source_revision="rev-1",
                body_markdown="Another document.",
            ),
            request_key="k2",
            route="a",
        ).unwrap()

    calls: list[str] = []
    fail_once = [True]

    def fake_post(
        url: str, *, headers: dict[str, str], json: dict[str, object], timeout: int
    ) -> _FakeResponse:
        calls.append(url)
        assert headers["x-goog-api-key"] == "gem-key"
        if fail_once[0]:
            fail_once[0] = False
            return _FakeResponse(503, {"error": {"message": "temporary"}})
        return _FakeResponse(
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": '{"summary": "Portable SQLite design.", "takeaways": ["Zero migrations"], "extracted_text": null}'
                                }
                            ]
                        }
                    }
                ]
            },
        )

    settings = IngestSettings.model_validate(
        {"GEMINI_API_KEY": "gem-key", "MINERVA_INGEST_MODEL": "gemini-3.5-flash-lite"}
    )
    # First job hits transient 503 (requeued to pending_api, reservation refunded), second succeeds
    budget_small = DailyBudget(server_file, Decimal("0.0040"))
    first_run = process_route_a_jobs(
        LIBRARY,
        tmp_path,
        server_file=server_file,
        budget=budget_small,
        settings=settings,
        post=fake_post,
    )
    assert first_run["processed"] == 1
    assert first_run["failed"] == 0

    # Next run under same small budget pauses the requeued job as over_cap
    second_run = process_route_a_jobs(
        LIBRARY,
        tmp_path,
        server_file=server_file,
        budget=budget_small,
        settings=settings,
        post=fake_post,
    )
    assert second_run["over_cap"] == 1
    counts = queue.status(workspace="team")["counts"]
    assert isinstance(counts, dict)
    assert counts["done"] == 1
    assert counts["over_cap"] == 1

    # Once budget cap rises, the paused over_cap job resumes and completes
    budget_higher = DailyBudget(server_file, Decimal("1.00"))
    third_run = process_route_a_jobs(
        LIBRARY,
        tmp_path,
        server_file=server_file,
        budget=budget_higher,
        settings=settings,
        post=fake_post,
    )
    assert third_run["processed"] == 1
    final_counts = queue.status(workspace="team")["counts"]
    assert isinstance(final_counts, dict)
    assert final_counts["done"] == 2
    assert final_counts["over_cap"] == 0


def test_route_a_openai_compatible_requires_pricing_and_succeeds_when_priced(
    tmp_path: Path,
) -> None:
    server_file = beside(tmp_path, LIBRARY.db_file)
    queue = IngestQueue(server_file)
    with LIBRARY.session(tmp_path) as session:
        _ = ingest_save(
            session,
            library=LIBRARY,
            queue=queue,
            workspace="team",
            title="OpenAI Compat Doc",
            document=SourceDocument(
                provider="notion",
                external_id="o1",
                source_revision="rev-1",
                body_markdown="Testing OpenAI-compatible Route A.",
            ),
            request_key="o1",
            route="a",
        ).unwrap()

    seen_urls: list[str] = []

    def fake_openai_post(
        url: str, *, headers: dict[str, str], json: dict[str, object], timeout: int
    ) -> _FakeResponse:
        seen_urls.append(url)
        assert headers["Authorization"] == "Bearer sk-compat"
        return _FakeResponse(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "content": '{"summary": "Compat summary.", "takeaways": ["Works on OpenAI-compat"], "extracted_text": null}'
                        }
                    }
                ]
            },
        )

    budget = DailyBudget(server_file, Decimal("1.00"))
    unpriced = IngestSettings.model_validate(
        {
            "MINERVA_INGEST_API_URL": "https://api.example.com/v1",
            "MINERVA_INGEST_API_KEY": "sk-compat",
            "MINERVA_INGEST_MODEL": "gpt-4o-mini",
        }
    )
    refused = process_route_a_jobs(
        LIBRARY,
        tmp_path,
        server_file=server_file,
        budget=budget,
        settings=unpriced,
        post=fake_openai_post,
    )
    assert refused["failed"] == 1
    assert seen_urls == []

    # Enqueue a new job with explicit per-million token prices
    with LIBRARY.session(tmp_path) as session:
        _ = ingest_save(
            session,
            library=LIBRARY,
            queue=queue,
            workspace="team",
            title="OpenAI Compat Doc 2",
            document=SourceDocument(
                provider="notion",
                external_id="o2",
                source_revision="rev-1",
                body_markdown="Testing priced OpenAI-compatible Route A.",
            ),
            request_key="o2",
            route="a",
        ).unwrap()
    priced = IngestSettings.model_validate(
        {
            "MINERVA_INGEST_API_URL": "https://api.example.com/v1",
            "MINERVA_INGEST_API_KEY": "sk-compat",
            "MINERVA_INGEST_MODEL": "gpt-4o-mini",
            "MINERVA_INGEST_INPUT_USD_PER_M": "0.15",
            "MINERVA_INGEST_OUTPUT_USD_PER_M": "0.60",
        }
    )
    summary = process_route_a_jobs(
        LIBRARY,
        tmp_path,
        server_file=server_file,
        budget=budget,
        settings=priced,
        post=fake_openai_post,
    )
    assert summary["processed"] == 1
    assert seen_urls == ["https://api.example.com/v1/chat/completions"]
    with LIBRARY.session(tmp_path) as session:
        rec = get(session, SOURCE, key="notion:o2", workspace="team")
        assert isinstance(rec, dict)
        assert "## AI summary (gpt-4o-mini, route A)" in str(rec["text"])


def test_route_b_subscription_cli_isolation_and_save_retry_after_enrichment(tmp_path: Path) -> None:
    # Verify CLI tool-restriction and stdin prompt flags for all three subscription CLIs
    claude_argv, claude_stdin = subscription_command("claude", "PROMPT")
    assert "--tools" in claude_argv and "" in claude_argv
    assert "--strict-mcp-config" in claude_argv
    assert claude_stdin == "PROMPT"

    codex_argv, codex_stdin = subscription_command("codex", "PROMPT")
    assert "--sandbox" in codex_argv and "read-only" in codex_argv
    assert "--ephemeral" in codex_argv
    assert "shell_tool" in codex_argv and "unified_exec" in codex_argv
    assert "mcp_servers={}" in codex_argv
    assert codex_stdin == "PROMPT"

    gemini_argv, gemini_stdin = subscription_command("gemini", "PROMPT")
    assert "PROMPT" not in gemini_argv
    assert gemini_stdin == "PROMPT"

    server_file = beside(tmp_path, LIBRARY.db_file)
    queue = IngestQueue(server_file)
    doc = SourceDocument(
        provider="notion",
        external_id="sub-1",
        source_revision="rev-1",
        body_markdown="Subscription processed document.",
    )
    with LIBRARY.session(tmp_path) as session:
        first_save = ingest_save(
            session,
            library=LIBRARY,
            queue=queue,
            workspace="team",
            title="Sub Doc",
            document=doc,
            request_key="sub-k1",
            route="b",
        ).unwrap()

    def fake_runner(argv: Sequence[str], *, stdin_text: str, timeout: int) -> CommandOutput:
        assert argv == claude_argv
        assert "Subscription processed document." in stdin_text
        return CommandOutput(
            0,
            '{"summary": "Claude subscription summary.", "takeaways": ["Zero API spend"], "extracted_text": null}',
            "",
        )

    result = process_subscription_jobs(
        LIBRARY, tmp_path, server_file=server_file, provider="claude", runner=fake_runner
    )
    assert result["processed"] == 1
    assert result["api_llm_cost_usd"] == "0.00"

    # Retrying the exact same request_key AFTER enrichment must replay cleanly (not conflict)
    with LIBRARY.session(tmp_path) as session:
        replay = ingest_save(
            session,
            library=LIBRARY,
            queue=queue,
            workspace="team",
            title="Sub Doc",
            document=doc,
            request_key="sub-k1",
            route="b",
        ).unwrap()
        assert replay["record"] == first_save["record"]

    # Re-saving identical raw content under a new request_key skips re-enrichment
    with LIBRARY.session(tmp_path) as session:
        resaved = ingest_save(
            session,
            library=LIBRARY,
            queue=queue,
            workspace="team",
            title="Sub Doc",
            document=doc,
            request_key="sub-k2",
            route="b",
        ).unwrap()
        assert resaved["skipped_enrichment"] is True
        assert resaved["job"] is None
        # Retrying that merged re-sync with the same request_key also replays cleanly
        merged_replay = ingest_save(
            session,
            library=LIBRARY,
            queue=queue,
            workspace="team",
            title="Sub Doc",
            document=doc,
            request_key="sub-k2",
            route="b",
        ).unwrap()
        assert merged_replay["record"] == resaved["record"]
        rec = get(session, SOURCE, key=doc.key, workspace="team")
        assert isinstance(rec, dict)
        assert "## AI summary (subscription-claude, route B)" in str(rec["text"])


def test_ingest_claim_fails_stale_job_before_processing(tmp_path: Path) -> None:
    server_file = beside(tmp_path, LIBRARY.db_file)
    queue = IngestQueue(server_file)
    with LIBRARY.session(tmp_path) as session:
        v1 = ingest_save(
            session,
            library=LIBRARY,
            queue=queue,
            workspace="team",
            title="Moving Doc",
            document=SourceDocument(
                provider="notion",
                external_id="moving-1",
                source_revision="rev-1",
                body_markdown="Version 1",
            ),
            request_key="mv-1",
            route="b",
        ).unwrap()
        v1_job = v1["job"]
        assert isinstance(v1_job, dict)
        job_id = str(v1_job["job_id"])

        _ = ingest_save(
            session,
            library=LIBRARY,
            queue=queue,
            workspace="team",
            title="Moving Doc",
            document=SourceDocument(
                provider="notion",
                external_id="moving-1",
                source_revision="rev-2",
                body_markdown="Version 2",
            ),
            request_key="mv-2",
            route="b",
            enqueue=False,
        ).unwrap()

        claimed = ingest_claim(session, queue, job_id=job_id, holder="worker-1", expected_route="b")
        assert isinstance(claimed, Failure)
        assert claimed.failure().code == "stale_version"
    final_job = queue.get(job_id)
    assert final_job is not None
    assert final_job.state == "failed"


def test_mcp_ingest_tools_end_to_end(tmp_path: Path) -> None:
    with serving(tmp_path) as caller:
        token = token_for(tmp_path, "ada")

        def call(tool: str, **given: object) -> dict[str, object]:
            return dict(caller.call(token, tool, arguments=json.loads(json.dumps(given))).body)

        saved = call(
            "ingest_save",
            workspace="team",
            title="Meeting Notes",
            data=SourceDocument(
                provider="notion",
                external_id="m1",
                source_revision="rev-1",
                body_markdown="Discussed launch milestones.",
            ).model_dump(mode="json"),
            request_key="mcp-save-1",
            route="b",
        )
        job = saved["job"]
        assert isinstance(job, dict)
        job_id = str(job["job_id"])
        assert job["state"] == "pending_mcp"

        pending = call("ingest_pending", workspace="team")
        pending_jobs = pending["jobs"]
        assert isinstance(pending_jobs, list)
        assert len(pending_jobs) == 1

        claimed = call("ingest_claim", job_id=job_id, lease_seconds=300)
        claimed_job = claimed["job"]
        assert isinstance(claimed_job, dict)
        assert claimed_job["state"] == "leased"
        assert claimed_job["lease_holder"] == "ada"

        submitted = call(
            "ingest_submit",
            job_id=job_id,
            record_version=1,
            model="chatgpt-5",
            request_key="mcp-sub-1",
            summary="Launch milestones agreed.",
            takeaways=["Ship Part 1"],
        )
        assert submitted["state"] == "done"

        replayed = call(
            "ingest_submit",
            job_id=job_id,
            record_version=1,
            model="chatgpt-5",
            request_key="mcp-sub-1",
            summary="Launch milestones agreed.",
            takeaways=["Ship Part 1"],
        )
        assert replayed == submitted

        status = call("ingest_status", workspace="team")
        status_counts = status["counts"]
        assert isinstance(status_counts, dict)
        assert status_counts["done"] == 1

        whole = call("read", collection=SOURCE, key="notion:m1", workspace="team")
        assert "## AI summary (chatgpt-5, route B)" in str(whole["text"])


def test_cli_ingest_status_and_invalid_api_url_validation(  # noqa: PLR0917  # Pytest fixtures are positional parameters.
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MINERVA_DATA_DIR", str(tmp_path))
    assert main(["ingest", "status"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"]["pending_mcp"] == 0
    assert payload["spent_today_usd"] == "0"

    # Malformed --api-url is rejected by IngestSettings validation
    assert main(["ingest", "process", "--route", "a", "--api-url", "not-a-url"]) == 1
    assert "invalid ingest options" in capsys.readouterr().err
