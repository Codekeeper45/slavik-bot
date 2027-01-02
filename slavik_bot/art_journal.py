"""Keep the evidence of each call separate from the version chosen for delivery."""
from __future__ import annotations

import hashlib
import logging
import time
from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4

from .art_base import _call_generate_image
from .art_spec import ArtBrief, ArtSource, ArtSpecV2, ReferenceBinding, ReferencePlacement, RenderReceipt

log = logging.getLogger(__name__)


@contextmanager
def attempt(run, stage, *, model="", manifest=None):
    row = dict(attempt_id=uuid4().hex, stage=stage, requested_model=model,
               revision=max(1, run.job.rendered_revision), started_at=time.time(),
               input_manifest=manifest, status="completed")
    if not hasattr(run, "attempts"):
        run.attempts = []
    run.attempts.append(row)
    try:
        yield row
    except BaseException as exc:
        row.update(status="failed", error_code=type(exc).__name__)
        raise
    finally:
        row["finished_at"] = time.time()


async def render_attempt(run, stage, llm, prompt, **kwargs):
    meta = kwargs["meta_out"]
    manifest = dict(
        prompt=prompt,
        slots=[entry.get("slot") if entry.get("slot") is not None else "draft" for entry in kwargs["ref_entries"]],
    )
    with attempt(run, stage, model=kwargs["model"], manifest=manifest) as row:
        if stage == "clarification":
            row["revision"] = max(run.job.requested_revision, run.job.rendered_revision + 1)
        try:
            raw, mime = await _call_generate_image(llm, prompt, **kwargs)
        finally:
            row["result"] = dict(meta)
        row.update(actual_model=meta.get("actual_model"), artifact_id=hashlib.sha256(raw).hexdigest())
        return raw, mime


async def qa_attempt(run, check, raw, mime, prompt, model, allow_nsfw, **kwargs):
    report = {}
    manifest = dict(prompt=prompt, slots=kwargs.get("ref_slots"))
    with attempt(run, "qa", model=model, manifest=manifest) as row:
        digest = hashlib.sha256(raw).hexdigest()
        row.update(qa_report=report, artifact_id=digest)
        ok, hint = await check(raw, mime, prompt, model, allow_nsfw, report_out=report, **kwargs)
        status = "unverified" if hint == "qa_skipped" else "passed" if ok else "failed"
        report.update(status=status, hint=hint, readback=list(kwargs.get("readback") or []), artifact_id=digest)
        row.update(status=status, actual_model=report.get("model"))
        return ok, hint


def origin(run):
    return dict(chat_id=run.job.chat_id, source_msg_id=int(run.job.ask.get("msg_id") or run.reply_to_msg_id or 0),
                delivered_msg_id=int(getattr(run, "sent_id", 0) or 0), created_at_origin=run.job.created_at)


async def save_attempts(db, run):
    if not hasattr(db, "save_art_attempt"):
        return
    try:
        for row in run.attempts:
            await db.save_art_attempt(**origin(run), job_id=run.job.job_id, **row)
    except Exception:
        log.exception("Art attempt persistence failed for job %s", run.job.job_id)


async def sync_job_state(
    db,
    job,
    stage: str,
    *,
    spec_id: str | None = None,
    artifact_id: str | None = None,
    delivery_key: str | None = None,
    delivered_msg_id: int | None = None,
    quota_state: str | None = None,
) -> None:
    """Persist durable job lifecycle stage without ever crashing a live art job."""
    job.stage = stage
    if db is None or not hasattr(db, "upsert_art_job_state"):
        return
    try:
        rev = max(1, int(getattr(job, "rendered_revision", 0) or getattr(job, "requested_revision", 1) or 1))
        await db.upsert_art_job_state(
            chat_id=int(job.chat_id),
            job_id=str(job.job_id),
            stage=str(stage),
            revision=rev,
            execution_key=f"{int(job.chat_id)}:{job.job_id}:{rev}",
            spec_id=spec_id,
            artifact_id=artifact_id,
            delivery_key=delivery_key,
            delivered_msg_id=delivered_msg_id,
            quota_state=quota_state,
        )
    except Exception:
        log.debug("art_job_state sync skipped for job %s stage=%s", getattr(job, "job_id", "?"), stage)


def delivery_spec(run, parent):
    job, meta = run.job, run.gen_meta
    reports = [row["qa_report"] for row in run.attempts if row.get("qa_report")]
    plan = {
        **run.plan, **meta, "pack": run.pack, "requested_size": run.size, "edit_box": run.edit_box,
        "board_ids": [b["board_id"] for b in meta.get("boards", [])],
        "ask": job.ask.get("text") or "", "ask_author": job.ask.get("author") or "",
        "ask_msg_id": str(job.ask.get("msg_id") or ""),
        "qa_report": reports, "qa_model": reports[-1].get("model") if reports else None,
        "qa_status": job.qa_status, "qa_verdict": job.qa_verdict, "ref_notes": run.ref_notes_clean,
        "diff_metrics": run.diff_metrics,
    }
    brief = getattr(run, "art_brief", None) or ArtBrief(
        original_request=plan["ask"] or job.raw_request, agent_interpretation=job.raw_request,
        request_source=ArtSource(kind="chat_msg", chat_id=job.chat_id, msg_id=origin(run)["source_msg_id"],
                                 author_id=job.user_id),
    )
    brief = replace(brief, selected_visual_sources=[], participant_sources=[])
    digest = hashlib.sha256(run.img_bytes).hexdigest()
    selected = next((a for a in reversed(run.attempts) if a.get("artifact_id") == digest
                     and a["stage"] in ("composite", "render", "repair", "clarification")), {})
    # When final image came from local_composite / take_zones (stage="composite") or derived crop,
    # inherit renderer receipt fields (requested_model, mapping, masks, fallback_history) from parent render/repair!
    render_src = selected if selected.get("stage") in ("render", "repair", "clarification") else next(
        (a for a in reversed(run.attempts) if a.get("stage") in ("repair", "clarification", "render")), {}
    )
    if not selected:
        selected = render_src
    selected_meta = (render_src or selected).get("result") or {}
    receipt = RenderReceipt(
        attempt_id=selected.get("attempt_id", "") or render_src.get("attempt_id", ""),
        requested_model=render_src.get("requested_model", "") or selected.get("requested_model", ""),
        actual_model=meta.get("actual_model", "") or render_src.get("actual_model", ""),
        requested_size=run.size, actual_size=meta.get("size"),
        artifact_id=str(run.sent_id), digest=digest,
        mask_requested=selected_meta.get("mask_requested", False), mask_applied=selected_meta.get("mask_applied", False),
        mask_rejected_by_provider=selected_meta.get("mask_rejected_by_provider", False),
        rejected_parameters=selected_meta.get("rejected_parameters", []), fallback_history=selected_meta.get("fallback_history", []),
    )
    timing_row = render_src if (render_src and render_src.get("finished_at") and render_src.get("started_at")) else selected
    if timing_row and timing_row.get("finished_at") and timing_row.get("started_at"):
        receipt.elapsed_ms = round(1000 * (timing_row["finished_at"] - timing_row["started_at"]))
    bindings = []
    for entry, (raw, _) in zip(run.ref_entries, run.ref_images):
        slot = entry["slot"]
        ref_id = f"{job.job_id}:{slot}"
        source = ArtSource(
            source_id=ref_id, kind=entry["kind"], chat_id=entry.get("chat_id") or entry.get("source_chat_id"),
            msg_id=entry.get("msg_id") or entry.get("source_msg_id"), media_id=entry.get("media_id"),
            author_id=entry.get("user_id"), content_hash=hashlib.sha256(raw).hexdigest(), metadata=entry,
        )
        bindings.append(ReferenceBinding(ref_id, source, original_slot=entry.get("derived_from_slot", slot),
                                         crop_box=entry.get("crop"), status="submitted"))
        brief.selected_visual_sources.append(source)
        if source.kind == "avatar":
            brief.participant_sources.append(source)
    _raw_gaps = getattr(run, "gaps", "") or ""
    if isinstance(_raw_gaps, str) and _raw_gaps.strip():
        plan["ref_gaps"] = _raw_gaps.strip()[:600]
    elif isinstance(_raw_gaps, (list, tuple)) and _raw_gaps:
        plan["ref_gaps"] = " | ".join(str(x).strip() for x in _raw_gaps if str(x).strip())[:600]
    # The selected renderer may only have received the draft and a subset.
    manifest = (render_src or selected).get("input_manifest") or {}
    for slot, place in zip(manifest.get("slots", []), selected_meta.get("mapping", [])):
        is_draft = (slot is None or slot == "draft")
        receipt.reference_map.append(ReferencePlacement(
            "draft" if is_draft else f"{job.job_id}:{slot}", receipt.attempt_id,
            place.get("physical_slot"), place.get("board_id"), place.get("tile_id")))
    return ArtSpecV2(
        job_id=job.job_id, revision=job.rendered_revision, parent_spec_id=parent.spec_id if parent else None,
        brief=brief, references=bindings, receipt=receipt, chain_spec=job.chain_spec,
        scene_prompt=run.scene_prompt, plan=plan,
        **{k: plan[k] for k in ("cast", "groups", "cast_continuity", "checklist", "staging", "beat", "shot", "changes", "invariants",
                                "objects", "panels", "texts", "composition", "uncertainties") if k in plan},
    )
