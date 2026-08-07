"""Form intake: the one hop Mise could not make on its own.

`/webhooks/intake` requires an `X-Mise-Signature`. Typeform cannot produce one —
a form vendor signs with *its* scheme, over *its* payload shape, using field IDs
nobody chose for readability. Something has to sit in between, and in most
agency stacks that something is a Make or n8n scenario. This module is the
argument that it does not have to be: one route, one mapping file, and no second
runtime holding a copy of the webhook secret
(docs/adr/0010-form-intake-bridge.md).

Three jobs, in this order:

**Verify with the provider's own scheme.** Typeform signs the raw body with
HMAC-SHA256 and base64-encodes it. Google Forms goes through Apps Script, which
can compute exactly the signature `/webhooks/intake` already expects, so it
reuses that verifier rather than inventing a weaker one. Each provider is
checked with the strongest thing it can actually produce, and — as in
`webhooks.py` — verification happens before the bytes reach a JSON parser.

**Map fields, and translate option labels.** `"Social Media Management"` is what
a client ticks; `social_media_management` is what the workflow's `when:` tests.
Getting that translation wrong is the *quiet* failure this module exists to
prevent: the client buys four services, three tasks are created, and nothing
anywhere is red. So an unrecognised option is a 400, never a dropped service.

**Hand off unchanged.** Once the payload is canonical it goes through
`runs.create_run` with the vendor's own submission ID as the event key, so a
Typeform redelivery is the same no-op a webhook redelivery already is.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from collections.abc import Mapping

from fastapi import APIRouter, HTTPException, Request, Response

from . import runs, webhooks, workflows
from .config import get_form_mappings, get_settings
from .runs import IntakeError
from .workflows import WorkflowError

log = logging.getLogger("mise.forms")

router = APIRouter(prefix="/forms", tags=["forms"])


class FormError(Exception):
    """The submission cannot be mapped onto workflow inputs. Always a 4xx."""


# --- verification ---------------------------------------------------------


def _verify_typeform(body: bytes, headers: Mapping[str, str]) -> None:
    """Typeform's own scheme: base64(HMAC-SHA256(secret, raw_body)).

    Base64 rather than hex, and with no timestamp header — which means there is
    no skew window to enforce and a captured request stays valid indefinitely.
    That is Typeform's design, not a shortcut taken here, and the mitigation is
    the one already in the system: the run's event key is the submission token,
    so replaying a captured delivery produces a `duplicate`, not a second
    onboarding.
    """
    settings = get_settings()
    if not settings.webhook_require_signature:
        return

    if not settings.typeform_secret:
        # Reachable route, no secret, signatures nominally required: anything
        # that found the URL would be accepted. Refusing is the only reading of
        # that configuration that is not a lie.
        raise HTTPException(503, "typeform intake needs TYPEFORM_SECRET to be set")

    signature = headers.get("Typeform-Signature")
    if not signature:
        raise HTTPException(401, "missing Typeform-Signature header")

    expected = base64.b64encode(
        hmac.new(settings.typeform_secret.encode(), body, hashlib.sha256).digest()
    ).decode()

    if not hmac.compare_digest(expected, signature.removeprefix("sha256=")):
        raise HTTPException(401, "signature mismatch")


def _verify_mise(body: bytes, headers: Mapping[str, str]) -> None:
    """Mise's own scheme, for senders that can compute it.

    Apps Script has `Utilities.computeHmacSha256Signature`, so a Google Form can
    sign its body and stamp a timestamp like any other client. Giving it a
    bearer token instead would have been less code and strictly worse: a token
    in a header authenticates the sender, a signature authenticates the *bytes*,
    and only one of those notices a body that changed in transit.
    """
    webhooks.verify_signature(
        body, headers.get("X-Mise-Signature"), headers.get("X-Mise-Timestamp")
    )


# --- payload shapes -------------------------------------------------------


def _typeform_value(answer: dict):
    """One Typeform answer, flattened to the value a workflow input wants."""
    kind = answer.get("type")

    if kind == "choice":
        choice = answer.get("choice") or {}
        return choice.get("label") or choice.get("other")

    if kind == "choices":
        choices = answer.get("choices") or {}
        labels = list(choices.get("labels") or [])
        # "Other" is free text the respondent typed. It will not be in the
        # option table and will therefore be rejected by name, which is the
        # point — a service nobody configured should not silently vanish.
        if other := choices.get("other"):
            labels.append(other)
        return labels

    # text, email, url, phone_number, date, number, boolean, file_url: Typeform
    # keys the value by the answer's own type, so this covers them all and any
    # new one without a branch per field type.
    return answer.get(kind)


def _typeform_answers(payload: dict) -> tuple[dict, str | None]:
    response = payload.get("form_response")
    if not isinstance(response, dict):
        raise FormError("not a Typeform form_response payload")

    # Hidden fields first so a visible answer wins if both carry the same key —
    # a hidden field is usually a default passed in the form URL.
    answers: dict = dict(response.get("hidden") or {})

    for answer in response.get("answers") or []:
        field = answer.get("field") or {}
        # `ref` is the identifier a human sets and that survives editing the
        # question; `id` changes when a question is deleted and re-added, which
        # is precisely when nobody remembers to update the mapping.
        if key := (field.get("ref") or field.get("id")):
            answers[key] = _typeform_value(answer)

    return answers, payload.get("event_id") or response.get("token")


def _google_forms_answers(payload: dict) -> tuple[dict, str | None]:
    """Apps Script posts `{event_id, answers: {question title: value}}`.

    Google Forms has no native webhook, so the sender is a script the agency
    owns (docs/04-integrations.md). Since we are specifying that script anyway,
    it sends a flat object keyed by question title rather than the internal
    entry IDs — the mapping file is then editable by whoever edits the form.
    """
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        raise FormError("expected an 'answers' object keyed by question title")
    return answers, payload.get("event_id") or payload.get("response_id")


# Adding a provider is two functions and a line here — deliberately the same
# shape as the adapter registry.
PROVIDERS = {
    "typeform": (_verify_typeform, _typeform_answers),
    "google_forms": (_verify_mise, _google_forms_answers),
}


# --- mapping --------------------------------------------------------------


def _sources(value) -> list[str]:
    return [str(value)] if isinstance(value, str) else [str(item) for item in value]


def to_inputs(workflow: str, answers: dict) -> dict:
    """Form answers → canonical workflow inputs, per `config/form_mappings.yaml`."""
    mapping = get_form_mappings().get(workflow)
    if not mapping:
        raise FormError(f"no form mapping configured for workflow '{workflow}'")

    payload: dict = {}
    for canonical, sources in (mapping.get("fields") or {}).items():
        for source in _sources(sources):
            value = answers.get(source)
            # An empty answer is not an answer. Skipping rather than accepting
            # it lets a later alias supply the value, and leaves the field
            # genuinely absent otherwise — so `create_run` reports it missing
            # instead of a workflow rendering an empty string into a board name.
            if value not in (None, "", []):
                payload[canonical] = value
                break

    unmapped = _translate_choices(payload, mapping.get("choices") or {})
    if unmapped:
        # Dropping these is the failure this module exists to prevent: the
        # client bought a service, no task was created, nothing is red. A
        # rejected delivery is the louder and more recoverable outcome —
        # Typeform keeps the response and can resend it once the mapping gains
        # the missing line.
        raise FormError(
            f"unrecognised option(s): {', '.join(sorted(set(unmapped)))} — add them to "
            f"the `choices` table for '{workflow}' in the form mapping, then resend"
        )

    return payload


def _translate_choices(payload: dict, tables: dict) -> list[str]:
    """Rewrite option labels in place. Returns the labels with no translation."""
    unmapped: list[str] = []

    for canonical, table in tables.items():
        if canonical not in payload:
            continue

        raw = payload[canonical]
        is_list = isinstance(raw, list)
        # A form whose option values were set to the slug rather than the prose
        # is already canonical and needs no translation — accept both.
        canonical_values = set(table.values())

        translated, rejected = [], []
        for label in raw if is_list else [raw]:
            key = str(label).strip()
            if key in table:
                translated.append(table[key])
            elif key in canonical_values:
                translated.append(key)
            else:
                rejected.append(key)

        unmapped.extend(rejected)
        if not rejected:
            payload[canonical] = translated if is_list else translated[0]

    return unmapped


def validate_mappings() -> dict[str, int]:
    """Check every mapping against its workflow. Called at boot.

    A mapping that cannot produce a workflow's required inputs is a typo, and
    the moment to find a typo is at startup — not when a client's submission
    arrives and gets a 400 that reads like the client's fault. Same argument as
    loading every workflow at boot (ADR-0001).
    """
    problems: list[str] = []
    covered: dict[str, int] = {}

    for name, mapping in get_form_mappings().items():
        try:
            workflow = workflows.get(name)
        except WorkflowError as exc:
            problems.append(f"'{name}': {exc}")
            continue

        fields = mapping.get("fields") or {}
        if missing := [key for key in workflow.required_inputs if key not in fields]:
            problems.append(
                f"'{name}': no form field mapped to required input(s): {', '.join(missing)}"
            )
        if stray := [key for key in (mapping.get("choices") or {}) if key not in fields]:
            problems.append(f"'{name}': `choices` table for unmapped field(s): {', '.join(stray)}")

        covered[name] = len(fields)

    if problems:
        raise FormError("invalid form mapping — " + "; ".join(problems))
    return covered


# --- route ----------------------------------------------------------------


@router.post("/{provider}/{workflow}")
async def form_intake(provider: str, workflow: str, request: Request, response: Response) -> dict:
    """Receive a form submission, map it, and start a run.

    Same contract as `/webhooks/intake`: verify, write rows, return 202, do no
    vendor I/O. Form vendors retry on timeout, so a handler that provisions
    inline turns one submission into three runs.
    """
    handlers = PROVIDERS.get(provider)
    if not handlers:
        raise HTTPException(404, f"unknown form provider '{provider}'")
    verify, extract = handlers

    body = await request.body()
    verify(body, request.headers)

    try:
        submission = json.loads(body)
    except ValueError:
        raise HTTPException(400, "body is not valid JSON") from None
    if not isinstance(submission, dict):
        raise HTTPException(400, "body must be a JSON object")

    try:
        answers, event_id = extract(submission)
        payload = to_inputs(workflow, answers)
    except FormError as exc:
        # Logged as well as returned: the 400 goes to a form vendor's delivery
        # log that nobody on the team reads.
        log.warning("%s → %s rejected: %s", provider, workflow, exc)
        raise HTTPException(400, str(exc)) from exc

    try:
        run_id, duplicate = runs.create_run(
            workflow, payload, source=provider, source_event_id=event_id
        )
    except (IntakeError, WorkflowError) as exc:
        log.warning("%s → %s rejected at intake: %s", provider, workflow, exc)
        raise HTTPException(400, str(exc)) from exc

    if duplicate:
        log.info("duplicate %s delivery for run %s", provider, run_id)
        response.status_code = 200
        return {"run_id": run_id, "status": "duplicate"}

    response.status_code = 202
    return {"run_id": run_id, "status": "accepted"}
