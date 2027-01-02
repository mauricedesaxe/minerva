"""Route A: unattended API-based enrichment using Gemini (`gemini-3.5-flash-lite` default) or an
OpenAI-compatible REST endpoint, bounded by `DailyBudget`.

Before each paid HTTP call, a conservative upper-bound cost is reserved atomically in
`DailyBudget`. If the daily cap would be exceeded, the job pauses cleanly in state `over_cap`
without sending the request. Unsent requests and HTTP >= 400 responses refund the reservation.
"""

import json
import re
import threading
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

import requests
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from returns.result import Failure, Result, Success

from minerva.captures import Provenance, Text
from minerva.environment import IngestSettings
from minerva.gemini import GEMINI_API_URL
from minerva.http_failure import TRANSIENT_REQUEST_ERRORS, describe, unsent
from minerva.http_provider import ProviderPost, ProviderResponse
from minerva.ingest_service import ingest_claim, ingest_submit
from minerva.ingest_store import IngestQueue
from minerva.library import Library
from minerva.serving.server_file import ServerFile
from minerva.serving.spending import DailyBudget, Reserved
from minerva.sources import SourceDocument, SourceEnrichment

DEFAULT_ROUTE_A_MODEL = "gemini-3.5-flash-lite"
GEMINI_FLASH_LITE_INPUT_USD_PER_M = Decimal("0.30")
GEMINI_FLASH_LITE_OUTPUT_USD_PER_M = Decimal("2.50")
_DEFAULT_MAX_OUTPUT_TOKENS = 1024
_TIMEOUT_SECONDS = 90
_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)


class EnrichmentReply(BaseModel):
    """Boundary schema for model JSON replies (Route A and Route B): ignores extra keys a model
    may emit while validating summary, takeaways and extracted_text field constraints."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore", frozen=True)

    summary: Text | None = None
    takeaways: tuple[Text, ...] = ()
    extracted_text: Text | None = None

    def to_enrichment(self) -> SourceEnrichment:
        return SourceEnrichment(
            summary=self.summary,
            takeaways=self.takeaways,
            extracted_text=self.extracted_text,
        )


@dataclass(frozen=True)
class RouteAFailure:
    code: str
    message: str
    retryable: bool = False


def build_enrichment_prompt(*, title: str, body_markdown: str) -> str:
    clipped = body_markdown[:60_000]
    return (
        "Summarize the following ingested document for a knowledge base.\n"
        "Return ONLY a valid JSON object with these keys:\n"
        '  "summary": a concise 1-3 sentence summary string,\n'
        '  "takeaways": a JSON array of 1 to 5 short takeaway strings,\n'
        '  "extracted_text": null (or extracted text string if the input is raw OCR/caption data).\n'
        "Do not wrap the JSON in markdown commentary.\n\n"
        f"Title: {title}\n\n"
        f"Content:\n{clipped}"
    )


def parse_enrichment_json(raw_text: str) -> Result[SourceEnrichment, str]:
    """Parse and validate a model's JSON text output into `SourceEnrichment`."""
    candidate = raw_text.strip()
    fenced = _JSON_FENCE.search(candidate)
    if fenced is not None:
        candidate = fenced.group(1).strip()
    else:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start != -1 and end > start:
            candidate = candidate[start : end + 1]
    try:
        reply = EnrichmentReply.model_validate_json(candidate)
    except ValidationError as error:
        return Failure(f"model output failed enrichment schema validation: {error}")
    enrichment = reply.to_enrichment()
    if enrichment.empty:
        return Failure("model returned an empty enrichment")
    return Success(enrichment)


def estimate_enrichment_cost_usd(
    prompt: str,
    *,
    max_output_tokens: int = _DEFAULT_MAX_OUTPUT_TOKENS,
    input_usd_per_m: Decimal = GEMINI_FLASH_LITE_INPUT_USD_PER_M,
    output_usd_per_m: Decimal = GEMINI_FLASH_LITE_OUTPUT_USD_PER_M,
) -> Decimal:
    """Conservative upper-bound USD estimate (1 byte <= 1 token)."""
    input_tokens = max(1, len(prompt.encode("utf-8")))
    input_cost = Decimal(input_tokens) * input_usd_per_m / Decimal(1_000_000)
    output_cost = Decimal(max_output_tokens) * output_usd_per_m / Decimal(1_000_000)
    return input_cost + output_cost


def _resolve_prices(settings: IngestSettings) -> Result[tuple[Decimal, Decimal], RouteAFailure]:
    if settings.input_usd_per_million is not None and settings.output_usd_per_million is not None:
        return Success((settings.input_usd_per_million, settings.output_usd_per_million))
    if settings.api_url is None and settings.model == DEFAULT_ROUTE_A_MODEL:
        return Success((GEMINI_FLASH_LITE_INPUT_USD_PER_M, GEMINI_FLASH_LITE_OUTPUT_USD_PER_M))
    return Failure(
        RouteAFailure(
            "unpriced_model",
            "Non-default Route A models or OpenAI-compatible endpoints require "
            + "MINERVA_INGEST_INPUT_USD_PER_M and MINERVA_INGEST_OUTPUT_USD_PER_M so "
            + "DailyBudget can bound spending accurately.",
        )
    )


def enrich_via_route_a(
    *,
    title: str,
    body_markdown: str,
    settings: IngestSettings,
    budget: DailyBudget,
    up_to: Decimal | None = None,
    post: ProviderPost = requests.post,
) -> Result[tuple[SourceEnrichment, Provenance], RouteAFailure]:
    """Call Gemini (default) or an OpenAI-compatible endpoint under `DailyBudget`."""
    api_key = settings.effective_api_key
    if not api_key:
        return Failure(
            RouteAFailure(
                "unconfigured",
                "Route A requires GEMINI_API_KEY (or MINERVA_INGEST_API_KEY with MINERVA_INGEST_API_URL).",
            )
        )
    prices = _resolve_prices(settings)
    if isinstance(prices, Failure):
        return prices
    in_price, out_price = prices.unwrap()
    prompt = build_enrichment_prompt(title=title, body_markdown=body_markdown)
    cap = budget.limit if up_to is None else min(up_to, budget.limit)
    estimated = estimate_enrichment_cost_usd(
        prompt, input_usd_per_m=in_price, output_usd_per_m=out_price
    )
    reserved = budget.reserve(estimated, up_to=cap)
    if reserved is None:
        return Failure(
            RouteAFailure("over_cap", "Daily API spending cap reached; pausing Route A jobs.")
        )
    if settings.api_url is not None:
        raw = _call_openai_compat(
            post=post,
            base_url=settings.api_url,
            api_key=api_key,
            model=settings.model,
            prompt=prompt,
            budget=budget,
            reserved=reserved,
        )
    else:
        raw = _call_gemini(
            post=post,
            api_key=api_key,
            model=settings.model,
            prompt=prompt,
            budget=budget,
            reserved=reserved,
        )
    if isinstance(raw, Failure):
        return raw
    parsed = parse_enrichment_json(raw.unwrap())
    if isinstance(parsed, Failure):
        return Failure(RouteAFailure("invalid_reply", parsed.failure()))
    return Success((parsed.unwrap(), Provenance(model=settings.model, route="a")))


def process_route_a_jobs(
    library: Library,
    data_dir: Path,
    *,
    server_file: ServerFile,
    budget: DailyBudget,
    settings: IngestSettings,
    workspace: str | None = None,
    limit: int = 20,
    up_to: Decimal | None = None,
    holder: str = "route-a-worker",
    stopping: threading.Event | None = None,
    post: ProviderPost = requests.post,
) -> dict[str, object]:
    """Claim and process up to `limit` pending or paused Route A jobs."""
    queue = IngestQueue(server_file)
    pending = queue.list_pending(route="a", workspace=workspace, limit=limit)
    processed = 0
    over_cap = 0
    failed = 0
    errors: list[str] = []

    for job in pending:
        if stopping is not None and stopping.is_set():
            break
        with library.session(data_dir) as session:
            claimed = ingest_claim(
                session, queue, job_id=job.job_id, holder=holder, expected_route="a"
            )
        if isinstance(claimed, Failure):
            continue
        payload = claimed.unwrap()
        record = payload["record"]
        if not isinstance(record, dict):
            continue
        doc = SourceDocument.model_validate_json(json.dumps(record["data"]))
        result = enrich_via_route_a(
            title=str(record["title"]),
            body_markdown=doc.body_markdown,
            settings=settings,
            budget=budget,
            up_to=up_to,
            post=post,
        )
        if isinstance(result, Failure):
            err = result.failure()
            if err.code == "over_cap":
                queue.set_state(job.job_id, state="over_cap", reason=err.message)
                over_cap += 1
                break
            queue.set_state(
                job.job_id,
                state="pending_api" if err.retryable else "failed",
                reason=err.message,
            )
            if not err.retryable:
                failed += 1
            errors.append(f"{job.job_id}: {err.message}")
            continue

        enrichment, provenance = result.unwrap()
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
                request_key=f"route-a-{job.job_id}-v{job.record_version}",
            )
        if isinstance(submitted, Failure):
            queue.set_state(job.job_id, state="failed", reason=submitted.failure().message)
            failed += 1
            errors.append(f"{job.job_id}: {submitted.failure().message}")
        else:
            processed += 1

    return {
        "route": "a",
        "model": settings.model,
        "processed": processed,
        "over_cap": over_cap,
        "failed": failed,
        "spent_today_usd": f"{budget.spent():f}",
        "daily_limit_usd": f"{budget.limit:f}",
        "errors": errors,
    }


class _GeminiPart(BaseModel):
    text: str = ""


class _GeminiContent(BaseModel):
    parts: list[_GeminiPart] = Field(default_factory=list)


class _GeminiCandidate(BaseModel):
    content: _GeminiContent = Field(default_factory=_GeminiContent)


class _GeminiGenerateResponse(BaseModel):
    candidates: list[_GeminiCandidate] = Field(default_factory=list)


class _OpenAIMessage(BaseModel):
    content: str | None = None


class _OpenAIChoice(BaseModel):
    message: _OpenAIMessage


class _OpenAIChatResponse(BaseModel):
    choices: list[_OpenAIChoice] = Field(default_factory=list)


def _send_budgeted_post(
    *,
    post: ProviderPost,
    url: str,
    headers: dict[str, str],
    body: dict[str, object],
    budget: DailyBudget,
    reserved: Reserved,
) -> Result[ProviderResponse, RouteAFailure]:
    try:
        response = post(url, headers=headers, json=body, timeout=_TIMEOUT_SECONDS)
    except (requests.exceptions.InvalidHeader, UnicodeEncodeError):
        budget.give_back(reserved)
        return Failure(RouteAFailure("invalid_key", "API key contains invalid header characters."))
    except TRANSIENT_REQUEST_ERRORS as error:
        if isinstance(error, requests.ConnectionError) and unsent(error):
            budget.give_back(reserved)
        return Failure(RouteAFailure("transport_error", describe(error), retryable=True))
    except requests.RequestException as error:
        budget.give_back(reserved)
        return Failure(RouteAFailure("request_error", describe(error), retryable=False))
    if response.status_code >= 400:
        budget.give_back(reserved)
        retryable = response.status_code in (408, 429) or response.status_code >= 500
        return Failure(
            RouteAFailure(
                "http_error", f"API returned HTTP {response.status_code}", retryable=retryable
            )
        )
    return Success(response)


def _call_gemini(
    *,
    post: ProviderPost,
    api_key: str,
    model: str,
    prompt: str,
    budget: DailyBudget,
    reserved: Reserved,
) -> Result[str, RouteAFailure]:
    url = f"{GEMINI_API_URL}/{model}:generateContent"
    body: dict[str, object] = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "maxOutputTokens": _DEFAULT_MAX_OUTPUT_TOKENS,
        },
    }
    sent = _send_budgeted_post(
        post=post,
        url=url,
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        body=body,
        budget=budget,
        reserved=reserved,
    )
    if isinstance(sent, Failure):
        return sent
    try:
        parsed = _GeminiGenerateResponse.model_validate(sent.unwrap().json())
    except (ValueError, ValidationError) as error:
        return Failure(RouteAFailure("invalid_reply", f"unexpected Gemini response: {error}"))
    text = "".join(part.text for cand in parsed.candidates for part in cand.content.parts).strip()
    if not text:
        return Failure(RouteAFailure("invalid_reply", "Gemini returned no text parts"))
    return Success(text)


def _call_openai_compat(
    *,
    post: ProviderPost,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    budget: DailyBudget,
    reserved: Reserved,
) -> Result[str, RouteAFailure]:
    url = f"{base_url.rstrip('/')}/chat/completions"
    body: dict[str, object] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_object"},
        "max_tokens": _DEFAULT_MAX_OUTPUT_TOKENS,
    }
    sent = _send_budgeted_post(
        post=post,
        url=url,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        body=body,
        budget=budget,
        reserved=reserved,
    )
    if isinstance(sent, Failure):
        return sent
    try:
        parsed = _OpenAIChatResponse.model_validate(sent.unwrap().json())
    except (ValueError, ValidationError) as error:
        return Failure(
            RouteAFailure("invalid_reply", f"unexpected OpenAI-compatible response: {error}")
        )
    content = parsed.choices[0].message.content if parsed.choices else None
    if not content or not content.strip():
        return Failure(
            RouteAFailure("invalid_reply", "OpenAI-compatible endpoint returned no content")
        )
    return Success(content.strip())
