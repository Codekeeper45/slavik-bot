"""Unified Capability Registry for Slavik (v41.0 W2).

Single source of truth describing effects, parallel-safety, side-effect update barriers,
transport availability, exact Python SDK signatures, and live chat-scoped Step-0 SDK catalog
across BOTH direct LLM tool calls and Python REPL calls.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any, Mapping, Optional


@dataclass(frozen=True, slots=True)
class CapabilitySpec:
    name: str
    effects: frozenset[str]          # read | mutate | send | external_llm | local
    parallel_safe: bool = False      # safe to run concurrently via asyncio.gather in api.batch([...])
    check_turn_updates: bool = False # poll mid-turn user refinements before external side-effects
    transports: frozenset[str] = frozenset({"llm", "python"})
    quota_kind: str = ""             # web | art | media | llm | vision | semantic | ""
    owner_only: bool = False
    category: str = ""               # files | studio | QA | data | output | ""
    signature: str = ""              # exact Python SDK signature when 'python' in transports
    returns: tuple[str, ...] = ()    # compact factual return fields / type summary
    availability_key: str = ""       # toster_archive | allow_art | allow_voice | allow_stickers | owner_only | ""


SDK_CATEGORIES: tuple[str, ...] = ("files", "studio", "QA", "data", "output")

_PY = frozenset({"python"})
_LLM = frozenset({"llm"})
_BOTH = frozenset({"llm", "python"})

_SPECS: tuple[CapabilitySpec, ...] = (
    # --- WorkState & BatchManifest ---
    CapabilitySpec("work_plan", frozenset({"read", "mutate"}), transports=_LLM),
    CapabilitySpec(
        "batch",
        frozenset({"read", "mutate"}),
        transports=_PY,
        category="data",
        signature="batch(calls, *, max_concurrency=6)",
        returns=("ok", "transport_ok", "operation_ok", "status", "result"),
    ),
    CapabilitySpec(
        "batch_create",
        frozenset({"mutate"}),
        transports=_PY,
        category="data",
        signature="batch_create(items, title='', plan_id='')",
        returns=("ok", "batch_id", "revision", "expected", "missing_indices"),
    ),
    CapabilitySpec(
        "batch_record",
        frozenset({"mutate"}),
        transports=_PY,
        signature="batch_record(batch_id, item_id, status, output_refs=None, metrics=None, error_code=None)",
        returns=("ok", "batch_id", "revision", "completed", "failed", "host_verified_files"),
    ),
    CapabilitySpec(
        "batch_record_many",
        frozenset({"mutate"}),
        transports=_PY,
        category="data",
        signature="batch_record_many(batch_id, records)",
        returns=("ok", "batch_id", "revision", "completed", "failed", "host_verified_files", "missing_files"),
    ),
    CapabilitySpec(
        "batch_status",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        category="data",
        signature="batch_status(batch_id)",
        returns=("ok", "batch_id", "revision", "items", "host_verified_files", "missing_files"),
    ),
    # --- Files & Media Staging ---
    CapabilitySpec(
        "stage_media",
        frozenset({"read", "local"}),
        parallel_safe=True,
        transports=_PY,
        category="files",
        signature="stage_media(source, filename='')",
        returns=("ok", "artifact_id", "path", "mime", "bytes", "sha256", "source", "probe"),
    ),
    CapabilitySpec(
        "download_media",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        category="files",
        signature="download_media(source, filename='', start_sec=0.0, end_sec=0.0, max_height=720, audio_only=False)",
        returns=("ok", "path", "duration", "width", "height", "has_audio", "size_bytes"),
    ),
    CapabilitySpec(
        "download_chat_media",
        frozenset({"read"}),
        parallel_safe=True,
        category="files",
        signature="download_chat_media(msg_id, filename='', *, offset=0, length=0)",
        returns=("path",),
    ),
    CapabilitySpec(
        "list_avatars",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        signature="list_avatars(user_ref='sender', limit=12, cursor='')",
        returns=("subject_user_id", "items", "next_cursor"),
    ),
    CapabilitySpec(
        "download_avatar",
        frozenset({"read"}),
        parallel_safe=True,
        category="files",
        signature="download_avatar(user_ref='sender', index=0, ref='', filename='')",
        returns=("path",),
    ),
    CapabilitySpec(
        "download_avatars",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        signature="download_avatars(refs)",
        returns=("paths",),
    ),
    CapabilitySpec(
        "fetch_file",
        frozenset({"read"}),
        parallel_safe=True,
        category="files",
        signature="fetch_file(url, filename='', referer='', allow_html=False)",
        returns=("path",),
    ),
    CapabilitySpec(
        "download_file",
        frozenset({"read"}),
        parallel_safe=True,
        signature="download_file(url, filename='', referer='', allow_html=False)",
        returns=("path",),
    ),
    CapabilitySpec(
        "download_gallery",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        category="files",
        signature="download_gallery(url, max_items=10, out_dir='/workspace/gallery')",
        returns=("ok", "paths", "count", "backend", "ready_for_send_album", "author", "work_url", "title"),
    ),
    CapabilitySpec(
        "list_project_artifacts",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        category="files",
        signature="list_project_artifacts()",
        returns=("ok", "count", "artifacts"),
    ),
    CapabilitySpec(
        "check_chat_duplicates",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        category="files",
        signature="check_chat_duplicates(items, max_hamming=5)",
        returns=("ok", "checked", "fresh_count", "fresh_items", "results"),
    ),
    CapabilitySpec(
        "download_audio",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        category="files",
        signature="download_audio(query_or_url, filename='', start_sec=0.0, end_sec=0.0, platform='youtube')",
        returns=("ok", "path", "duration", "size_bytes"),
    ),
    # --- Studio (Voice, Art, Music, Reference Boards) ---
    CapabilitySpec(
        "tts_to_file",
        frozenset({"mutate", "external_llm"}),
        parallel_safe=False,
        transports=_PY,
        category="studio",
        signature="tts_to_file(text, filename='', voice_id='', style='', scene='', pace='', accent='', workspace_only=False)",
        returns=("ok", "path", "duration_sec", "bytes", "provider", "resolved_voice_id", "model", "sha256"),
        quota_kind="tts",
        availability_key="allow_voice",
    ),
    CapabilitySpec(
        "tts_to_files", frozenset({"mutate", "external_llm"}), transports=_PY, category="studio",
        availability_key="allow_voice", quota_kind="tts",
        signature="tts_to_files(items, concurrency=3, workspace_only=False)",
        returns=("ok", "succeeded", "failed", "results"),
    ),
    CapabilitySpec(
        "build_multivoice_track", frozenset({"mutate", "external_llm"}), transports=_PY, category="studio",
        availability_key="allow_voice", quota_kind="tts",
        signature="build_multivoice_track(lines, dst, gap_sec=0.22, normalize=True)",
        returns=("ok", "path", "timeline", "truncated_lines"),
    ),
    CapabilitySpec(
        "build_audio_pack", frozenset({"mutate", "external_llm"}), transports=_PY, category="studio",
        availability_key="allow_voice", quota_kind="tts",
        signature=(
            "build_audio_pack(items=None, out_dir='/workspace/audio_pack', *, base_audio='', "
            "notes=None, format='mp3', normalize=True, demo_path='')"
        ),
        returns=("ok", "paths", "titles", "demo_path", "ready_for_send_album", "stats"),
    ),
    CapabilitySpec(
        "dub_video", frozenset({"mutate", "external_llm"}), transports=_PY, category="studio",
        availability_key="allow_voice", quota_kind="tts",
        signature=(
            "dub_video(src_video, lines, dst, mode='duck', orig_vol=0.14, voice_vol=1.45, burn_subs=True, "
            "gap_sec=0.2)"
        ),
        returns=("ok", "path", "timeline", "truncated_lines"),
    ),
    CapabilitySpec(
        "ffmpeg_run", frozenset({"local", "mutate"}), transports=_PY, category="studio",
        signature="ffmpeg_run(args, timeout=180)",
        returns=("ok", "returncode", "stderr_tail"),
    ),
    CapabilitySpec(
        "mix_or_replace_audio", frozenset({"local", "mutate"}), transports=_PY, category="studio",
        signature=(
            "mix_or_replace_audio(video_path, audio_path, dst, mode='replace', video_vol=0.25, "
            "audio_vol=1.0, loop_audio=False)"
        ),
        returns=("ok", "path"),
    ),
    CapabilitySpec(
        "trim_media", frozenset({"local", "mutate"}), transports=_PY, category="studio",
        signature="trim_media(src, dst, start_sec=0.0, end_sec=0.0, speed=1.0, mute=False)",
        returns=("ok", "path"),
    ),
    CapabilitySpec(
        "convert_media", frozenset({"local", "mutate"}), transports=_PY, category="studio",
        signature="convert_media(src, dst, container='mkv')",
        returns=("ok", "path"),
    ),
    CapabilitySpec(
        "concat_videos", frozenset({"local", "mutate"}), transports=_PY, category="studio",
        signature=(
            "concat_videos(paths, dst, width=None, height=None, fps=30, xfade_sec=0.0, "
            "normalize_audio=True)"
        ),
        returns=("ok", "path"),
    ),
    CapabilitySpec(
        "detect_beats", frozenset({"local", "read"}), transports=_PY, category="studio",
        signature="detect_beats(audio_path, start_sec=0.0, end_sec=0.0, min_gap=0.34, sensitivity=1.35)",
        returns=("ok", "beats"),
    ),
    CapabilitySpec(
        "build_song_mashup", frozenset({"local", "mutate"}), transports=_PY, category="studio",
        signature=(
            "build_song_mashup(clips, song_path, dst, lyrics=None, song_start=0.0, song_end=0.0, "
            "minus_path='', karaoke_fallback=True, melody=False, grid=0.5, voice_db=-14.0, music_db=-20.0, "
            "width=1280, height=720, show_lyric=True, show_source_badge=False, beat_zoom=True)"
        ),
        returns=("ok", "path"),
    ),
    CapabilitySpec(
        "kimo_call", frozenset({"local", "mutate"}), transports=_PY, category="studio",
        signature="kimo_call(tool, arguments=None, *, observe=False, **kwargs)",
        returns=("ok", "result"),
    ),
    CapabilitySpec(
        "generate_art_to_file",
        frozenset({"mutate", "external_llm"}),
        parallel_safe=False,
        quota_kind="art",
        category="studio",
        signature=(
            "generate_art_to_file(prompt, filename='', refs=None, ref_msg_ids=None, ref_media_ids=None, "
            "ref_urls=None, ref_notes='', edit_mode=False, use_prompt_master=True, aspect_ratio='', "
            "observe=False, participant_names=None, pack='auto', size='', edit_box=None, mask_path='', "
            "review='auto', include_sender_avatar=False)"
        ),
        returns=("ok", "path", "mime", "size_bytes"),
        availability_key="allow_art",
    ),
    CapabilitySpec(
        "generate_arts_to_files",
        frozenset({"mutate", "external_llm"}),
        parallel_safe=False,
        quota_kind="art",
        category="studio",
        signature="generate_arts_to_files(items, concurrency=3)",
        returns=("ok", "succeeded", "failed", "results"),
        availability_key="allow_art",
    ),
    CapabilitySpec(
        "generate_image",
        frozenset({"mutate", "external_llm"}),
        parallel_safe=False,
        transports=_PY,
        quota_kind="art",
        signature=(
            "generate_image(prompt, refs=None, use_prompt_master=True, filename='', "
            "edit_mode=False, ref_notes='', aspect_ratio='')"
        ),
        returns=("path",),
        availability_key="allow_art",
    ),
    CapabilitySpec(
        "search_voices",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        category="studio",
        signature="search_voices(query='', language='ru', limit=8)",
        returns=("ok", "count", "voices"),
        availability_key="allow_voice",
    ),
    CapabilitySpec(
        "search_music",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        quota_kind="web",
        category="studio",
        signature="search_music(query, limit=6, source='youtube', max_duration_sec=900)",
        returns=("tracks",),
    ),
    CapabilitySpec(
        "make_ref_board",
        frozenset({"local"}),
        parallel_safe=False,
        transports=_PY,
        category="studio",
        signature="make_ref_board(refs, labels=None, layout='row', tile_px=0, output='')",
        returns=("path", "width", "height"),
    ),
    # --- Deterministic & Multimodal QA ---
    CapabilitySpec(
        "probe_media",
        frozenset({"read", "local"}),
        parallel_safe=True,
        transports=_PY,
        category="QA",
        signature="probe_media(path)",
        returns=("ok", "path", "duration", "duration_sec", "sample_rate", "channels", "width", "height", "size_bytes"),
    ),
    CapabilitySpec(
        "audio_stats",
        frozenset({"read", "local"}),
        parallel_safe=True,
        transports=_PY,
        category="QA",
        signature="audio_stats(paths, pitch=False)",
        returns=("decoded", "duration_sec", "sample_rate", "channels", "rms_dbfs", "peak_dbfs", "clipped_samples", "silence", "pitch"),
    ),
    CapabilitySpec(
        "verify_deliverable",
        frozenset({"read", "local"}),
        parallel_safe=True,
        transports=_PY,
        category="QA",
        signature="verify_deliverable(paths, *, pitch=False, observe=False)",
        returns=("ok", "count", "passed", "failed", "all_inline_ready", "items"),
    ),
    CapabilitySpec(
        "look",
        frozenset({"read", "local"}),
        parallel_safe=True,
        transports=_PY,
        category="QA",
        signature="look(path, crop=None, label='', pin=False)",
        returns=("observation_id", "width", "height"),
    ),
    CapabilitySpec(
        "observe",
        frozenset({"read", "local"}),
        parallel_safe=True,
        transports=_PY,
        signature="observe(path, crop=None, label='', pin=False)",
        returns=("observation_id", "width", "height"),
    ),
    CapabilitySpec(
        "render_preview",
        frozenset({"read", "local"}),
        parallel_safe=False,
        transports=_PY,
        category="QA",
        signature=(
            "render_preview(path, output='', viewport=None, pages=None, full_page=False, "
            "observe=False, actions=None, wait_ms=None)"
        ),
        returns=("ok", "path", "width", "height", "bytes", "renderer", "js_executed"),
    ),
    CapabilitySpec(
        "inspect_artifact",
        frozenset({"read", "local"}),
        parallel_safe=True,
        transports=_PY,
        category="QA",
        signature="inspect_artifact(path)",
        returns=("ok", "exists", "path", "kind", "bytes", "sha256"),
    ),
    CapabilitySpec(
        "check_project",
        frozenset({"read", "local"}),
        parallel_safe=False,
        transports=_PY,
        category="QA",
        signature="check_project(path, commands=None, timeout=30)",
        returns=("files", "syntax", "imports", "runs"),
    ),
    CapabilitySpec(
        "preflight_verify_media",
        frozenset({"read", "local"}),
        parallel_safe=True,
        transports=_PY,
        signature="preflight_verify_media(path, expect_audio=False)",
        returns=("ok", "warnings", "info"),
    ),
    CapabilitySpec(
        "inspect_image",
        frozenset({"read", "external_llm"}),
        parallel_safe=True,
        quota_kind="vision",
        category="QA",
        signature="inspect_image(path_or_msg_id, question='Подробно опиши изображение: заголовок, цвета, легенду, цифры и текст.')",
        returns=("text",),
    ),
    CapabilitySpec(
        "vision",
        frozenset({"read", "external_llm"}),
        parallel_safe=True,
        transports=_PY,
        quota_kind="vision",
        signature="vision(path_or_msg_id, question='Подробно опиши изображение и текст на нём.')",
        returns=("text",),
    ),
    CapabilitySpec(
        "web_inspect_image",
        frozenset({"read", "external_llm"}),
        parallel_safe=True,
        quota_kind="vision",
        signature="web_inspect_image(url, question='')",
        returns=("text",),
    ),
    CapabilitySpec(
        "inspect_video",
        frozenset({"read", "external_llm"}),
        parallel_safe=False,
        quota_kind="vision",
        category="QA",
        signature="inspect_video(target=None, question='', start_sec=0.0, end_sec=0.0, url='', message_id=0, media_id=0)",
        returns=("text",),
    ),
    CapabilitySpec(
        "ocr_vlm",
        frozenset({"read", "external_llm"}),
        parallel_safe=True,
        transports=_PY,
        quota_kind="vision",
        signature="ocr_vlm(target, hint='')",
        returns=("text",),
    ),
    CapabilitySpec(
        "inspect_pdf",
        frozenset({"read", "external_llm"}),
        parallel_safe=True,
        transports=_PY,
        quota_kind="vision",
        signature="inspect_pdf(target, question='')",
        returns=("text",),
    ),
    # --- Pure Read-Only Search, History, Memory, Web & Analytics ---
    CapabilitySpec(
        "chat_sql",
        frozenset({"read"}),
        parallel_safe=True,
        category="data",
        signature="chat_sql(sql, params=None, limit=200)",
        returns=("ok", "rows", "rows_total"),
    ),
    CapabilitySpec(
        "chat_search",
        frozenset({"read"}),
        parallel_safe=True,
        category="data",
        signature=(
            "chat_search(query='', sender='', media_filter='all', limit=100, queries=None, "
            "before_id=0, min_id=0, reverse=False, deep=False, date_from='', date_to='', "
            "period='', exact=False, case_sensitive=False, regex=False, topic_ids=None)"
        ),
        returns=("messages",),
    ),
    CapabilitySpec(
        "chat_recent",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        signature="chat_recent(limit=100, offset_id=0, min_id=0, reverse=False, sender='', topic_ids=None)",
        returns=("messages",),
    ),
    CapabilitySpec(
        "chat_context",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        category="data",
        signature="chat_context(msg_id, before=8, after=8)",
        returns=("messages",),
    ),
    CapabilitySpec("chat_read_context", frozenset({"read"}), parallel_safe=True, transports=_LLM),
    CapabilitySpec(
        "chat_read_history",
        frozenset({"read"}),
        parallel_safe=True,
        signature=(
            "chat_read_history(mode='oldest', limit=30, after_id=0, before_id=0, date_from='', "
            "date_to='', period='', sender='', order='', include_service=False, topic_ids=None)"
        ),
        returns=("messages",),
    ),
    CapabilitySpec(
        "chat_topics",
        frozenset({"read"}),
        parallel_safe=True,
        signature="chat_topics(limit=40)",
        returns=("topics",),
    ),
    CapabilitySpec(
        "chat_analytics",
        frozenset({"read"}),
        parallel_safe=True,
        signature="chat_analytics(**kwargs)",
        returns=("report",),
    ),
    CapabilitySpec(
        "count_mentions",
        frozenset({"read"}),
        parallel_safe=True,
        signature="count_mentions(query='', *, queries=None, topic_ids='all', sender='', max_scan=3000)",
        returns=("total", "samples"),
    ),
    CapabilitySpec(
        "chat_semantic_search",
        frozenset({"read"}),
        parallel_safe=True,
        quota_kind="semantic",
        signature="chat_semantic_search(query, limit=600, period='recent', date_from='', date_to='', sender='', topic_ids=None)",
        returns=("report",),
    ),
    CapabilitySpec(
        "hybrid_search",
        frozenset({"read"}),
        parallel_safe=True,
        quota_kind="semantic",
        signature="hybrid_search(query, kinds=None, limit=10, topic_ids=None)",
        returns=("hits",),
    ),
    CapabilitySpec("get_chat_digest", frozenset({"read"}), parallel_safe=True, transports=_LLM),
    CapabilitySpec(
        "get_dossier",
        frozenset({"read"}),
        parallel_safe=True,
        transports=_PY,
        signature="get_dossier(target)",
        returns=("user_id", "facts", "portrait", "sections"),
    ),
    CapabilitySpec(
        "dossier",
        frozenset({"read", "mutate"}),
        parallel_safe=False,
        signature="dossier(action='read', **kwargs)",
        returns=("ok",),
    ),
    CapabilitySpec("recall", frozenset({"read"}), parallel_safe=True, transports=_LLM),
    CapabilitySpec(
        "search_memory",
        frozenset({"read"}),
        parallel_safe=True,
        signature="search_memory(query)",
        returns=("lore", "media", "memory"),
    ),
    CapabilitySpec(
        "list_media",
        frozenset({"read"}),
        parallel_safe=True,
        signature="list_media(query='', limit=20)",
        returns=("items",),
    ),
    CapabilitySpec("list_saved_media", frozenset({"read"}), parallel_safe=True, transports=_LLM),
    CapabilitySpec(
        "list_chat_sticker_packs",
        frozenset({"read"}),
        parallel_safe=True,
        signature="list_chat_sticker_packs(query='', limit=40, scan_messages=600)",
        returns=("packs",),
    ),
    CapabilitySpec(
        "get_tool_result",
        frozenset({"read"}),
        parallel_safe=True,
        signature="get_tool_result(ref_key)",
        returns=("text",),
    ),
    CapabilitySpec(
        "toster_archive_query",
        frozenset({"read"}),
        parallel_safe=True,
        category="data",
        signature=(
            "toster_archive_query(action='search', query='', speaker='', video='', date_from='', "
            "date_to='', order='', t='', sql='', params=None, limit=6, offset=0, exact_only=False, "
            "meaning=True, queries=None, role='', winner='', tie=False, nominated_min=0)"
        ),
        returns=("ok", "results"),
        availability_key="toster_archive",
    ),
    CapabilitySpec(
        "fetch_archive_words",
        frozenset({"read"}),
        parallel_safe=False,
        transports=_PY,
        quota_kind="web",
        signature="fetch_archive_words(text='', speaker='', lines=None, tts_fill=True, verify=True, fresh=False)",
        returns=("ok", "clips"),
        availability_key="toster_archive",
    ),
    CapabilitySpec(
        "web_search",
        frozenset({"read"}),
        parallel_safe=True,
        quota_kind="web",
        category="data",
        signature=(
            "web_search(query, topic='general', time_range='', max_results=5, search_depth='basic', "
            "include_domains=None, exclude_domains=None, include_images=False, include_raw_content=False, "
            "platform='', mode='fast', providers=None, read_top=0)"
        ),
        returns=("results",),
    ),
    CapabilitySpec(
        "web_image_search",
        frozenset({"read"}),
        parallel_safe=True,
        quota_kind="web",
        signature=(
            "web_image_search(query, max_results=6, source='all', prefer_canon=False, *, time_range='', "
            "region='', size='', image_type='', include_domains=None, exclude_domains=None, "
            "cursor=0, image_providers=None)"
        ),
        returns=("results",),
    ),
    CapabilitySpec(
        "reverse_image_search",
        frozenset({"read"}),
        parallel_safe=True,
        quota_kind="web",
        signature=(
            "reverse_image_search(*, source_msg_id=0, media_id=0, file_path='', image_url='', "
            "providers=None, crop=None, regions=None, frame_secs=None, max_results=8)"
        ),
        returns=("results",),
    ),
    CapabilitySpec(
        "web_extract",
        frozenset({"read"}),
        parallel_safe=True,
        quota_kind="web",
        category="data",
        signature="web_extract(urls, extract_depth='basic', format='markdown', include_images=False)",
        returns=("results",),
    ),
    CapabilitySpec(
        "fetch_url",
        frozenset({"read"}),
        parallel_safe=True,
        quota_kind="web",
        signature="fetch_url(url)",
        returns=("text",),
    ),
    CapabilitySpec(
        "pinterest_search",
        frozenset({"read"}),
        parallel_safe=True,
        quota_kind="web",
        signature="pinterest_search(query, max_results=6)",
        returns=("results",),
    ),
    CapabilitySpec(
        "pinterest_board",
        frozenset({"read"}),
        parallel_safe=True,
        quota_kind="web",
        signature="pinterest_board(board_or_url, max_results=10)",
        returns=("results",),
    ),
    CapabilitySpec(
        "video_search",
        frozenset({"read"}),
        parallel_safe=True,
        quota_kind="web",
        signature="video_search(query, max_results=5, platform='youtube')",
        returns=("results",),
    ),
    CapabilitySpec(
        "identify_audio",
        frozenset({"read"}),
        parallel_safe=True,
        signature="identify_audio(target)",
        returns=("ok", "artist", "title"),
    ),
    CapabilitySpec(
        "youtube_find_windows",
        frozenset({"read"}),
        parallel_safe=True,
        signature="youtube_find_windows(url, query, window_sec=30.0, max_hits=5)",
        returns=("ok", "windows"),
    ),
    CapabilitySpec(
        "style_consult",
        frozenset({"read", "external_llm"}),
        parallel_safe=True,
        quota_kind="llm",
        signature="style_consult(mode='theory', *, facts='', draft='', goal='', intensity='balanced')",
        returns=("text",),
    ),
    CapabilitySpec("shift_state", frozenset({"mutate", "local"}), parallel_safe=False, transports=_LLM),
    CapabilitySpec(
        "llm",
        frozenset({"read", "external_llm"}),
        parallel_safe=True,
        quota_kind="llm",
        signature="llm(prompt, model='', temperature=0.4)",
        returns=("text",),
    ),
    CapabilitySpec("render_html_to_png", frozenset({"local"}), parallel_safe=False, transports=_LLM),
    # --- Packaging & Outgoing Delivery (Strictly Ordered + Turn-Update Barrier) ---
    CapabilitySpec(
        "package_files",
        frozenset({"local"}),
        parallel_safe=False,
        transports=_PY,
        category="output",
        signature="package_files(paths, output='')",
        returns=("ok", "path", "files", "file_count", "bytes", "sha256", "archive_verified"),
    ),
    CapabilitySpec(
        "send_file",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        category="output",
        signature=(
            "send_file(path, caption='', voice_note=False, filename='', as_gif=False, "
            "title='', performer='', reply_to=0, replace_msg_id=0)"
        ),
        returns=("ok", "sent_msg_id"),
    ),
    CapabilitySpec(
        "send_photo",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        category="output",
        signature="send_photo(path, caption='', reply_to=0, replace_msg_id=0)",
        returns=("ok", "sent_msg_id"),
    ),
    CapabilitySpec(
        "send_video",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        category="output",
        signature=(
            "send_video(path, caption='', as_circle=False, as_gif=False, as_document=False, "
            "codec='h264', spoiler=False, filename='')"
        ),
        returns=("ok", "sent_msg_id", "filename", "kind"),
    ),
    CapabilitySpec(
        "send_album",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        category="output",
        signature="send_album(paths, caption='', titles=None, performer='')",
        returns=("ok", "sent_msg_ids", "inline_kind", "count"),
    ),
    CapabilitySpec(
        "send_voice",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        category="output",
        signature="send_voice(text, voice_id='', style='', scene='', pace='', accent='', speakers=None)",
        returns=("ok", "result"),
        availability_key="allow_voice",
    ),
    CapabilitySpec(
        "send_sticker_file",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        category="output",
        signature="send_sticker_file(path)",
        returns=("ok", "sent_msg_id"),
        availability_key="allow_stickers",
    ),
    CapabilitySpec(
        "send_message",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        signature="send_message(text, reply_to=None, quote_text='')",
        returns=("ok", "sent_msg_ids"),
    ),
    CapabilitySpec(
        "reply_to_message",
        frozenset({"send"}),
        check_turn_updates=True,
        signature="reply_to_message(text, message_id=None, target_user='', quote_text='')",
        returns=("ok",),
    ),
    CapabilitySpec(
        "send_quote",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        signature="send_quote(text, reply_to=None, quote_text='')",
        returns=("ok", "sent_msg_ids"),
    ),
    CapabilitySpec(
        "send_sticker",
        frozenset({"send"}),
        check_turn_updates=True,
        signature="send_sticker(doc_id=0, query='', emoji='', pack='', kind='sticker', live_search=False, caption='')",
        returns=("result",),
        availability_key="allow_stickers",
    ),
    CapabilitySpec(
        "send_web_image",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        signature="send_web_image(url, caption='', save_to_vault=False, title='', tags='')",
        returns=("ok", "sent_msg_id"),
    ),
    CapabilitySpec(
        "send_saved_media",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        signature="send_saved_media(media_id, caption='')",
        returns=("ok", "sent_msg_id"),
    ),
    CapabilitySpec(
        "send_poll",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        signature="send_poll(question, options, anonymous=False, multiple_choice=False, quiz_correct_index=None, explanation='')",
        returns=("ok", "sent_msg_id"),
    ),
    CapabilitySpec(
        "send_dice",
        frozenset({"send"}),
        check_turn_updates=True,
        quota_kind="media",
        signature="send_dice(emoji='🎲')",
        returns=("ok", "sent_msg_id", "value"),
    ),
    CapabilitySpec(
        "edit_my_message",
        frozenset({"mutate", "send"}),
        check_turn_updates=True,
        signature="edit_my_message(msg_id, text)",
        returns=("ok", "msg_id"),
    ),
    CapabilitySpec(
        "delete_my_message",
        frozenset({"mutate", "send"}),
        check_turn_updates=True,
        signature="delete_my_message(msg_ids=None, last_n=1, query='', move_to_topic=0)",
        returns=("ok", "result"),
    ),
    CapabilitySpec(
        "react",
        frozenset({"mutate", "send"}),
        check_turn_updates=True,
        signature="react(msg_id, emoji='👍', remove=False)",
        returns=("ok", "result"),
    ),
    CapabilitySpec(
        "click_bot_button",
        frozenset({"mutate", "send"}),
        check_turn_updates=True,
        signature="click_bot_button(message_id=0, button_text='', row=-1, col=-1)",
        returns=("text",),
    ),
    CapabilitySpec(
        "save_media",
        frozenset({"mutate"}),
        parallel_safe=False,
        signature="save_media(source, title, tags='', note='')",
        returns=("ok", "media_id"),
    ),
    CapabilitySpec("manage_operational_skill", frozenset({"mutate"}), transports=_LLM),
    CapabilitySpec(
        "save_memory",
        frozenset({"mutate"}),
        parallel_safe=False,
        signature="save_memory(title, content, aliases='', slug='', image_path='', scope='chat')",
        returns=("ok", "slug"),
    ),
    CapabilitySpec(
        "remember_user",
        frozenset({"mutate"}),
        parallel_safe=False,
        signature="remember_user(target, fact)",
        returns=("ok",),
    ),
    CapabilitySpec(
        "propose_skill",
        frozenset({"mutate"}),
        parallel_safe=False,
        signature="propose_skill(slug, title, description, code_recipe)",
        returns=("ok",),
    ),
    # Explicitly forbidden from Python sandbox
    CapabilitySpec("manage_self_settings", frozenset({"mutate"}), transports=_LLM, owner_only=True, availability_key="owner_only"),
)

CAPABILITY_REGISTRY: dict[str, CapabilitySpec] = {s.name: s for s in _SPECS}


def resolve_capability(method: str) -> Optional[CapabilitySpec]:
    return CAPABILITY_REGISTRY.get(str(method or "").strip())


def is_parallel_safe_rpc(method: str, args: Optional[dict[str, Any]] = None) -> bool:
    """True when an RPC call inside `api.batch([...])` is pure read-only and safe to run concurrently."""
    m = str(method or "").strip()
    if m == "dossier":
        act = str((args or {}).get("action") or "read").strip().lower()
        return act in ("read", "list")
    spec = CAPABILITY_REGISTRY.get(m)
    return bool(spec and spec.parallel_safe)


def requires_turn_update_check(method: str, args: Optional[dict[str, Any]] = None) -> bool:
    """True when an RPC call has external Telegram side-effects and must poll `ctx.updates` first."""
    m = str(method or "").strip()
    if m.startswith("send_"):
        return True
    spec = CAPABILITY_REGISTRY.get(m)
    return bool(spec and spec.check_turn_updates)


def list_python_capabilities() -> list[str]:
    return sorted(s.name for s in _SPECS if "python" in s.transports)


def sdk_availability(
    *,
    chat: Optional[Mapping[str, Any]] = None,
    chat_id: int = 0,
    settings: Any = None,
    is_owner: bool = False,
    extra_archive_chats: str = "",
    toster_archive: Optional[bool] = None,
) -> dict[str, bool]:
    """Compute objective capability availability flags for the active chat/context."""
    c = chat or {}
    cid = int(chat_id or c.get("chat_id") or 0)
    if toster_archive is None:
        if settings is not None and cid:
            try:
                from .tool_domains import toster_archive as _ta
                ta_ok = bool(_ta.offered(settings, cid, extra_chats=extra_archive_chats))
            except Exception:
                ta_ok = False
        else:
            ta_ok = False
    else:
        ta_ok = bool(toster_archive)
    return {
        "": True,
        "workspace": bool(c.get("allow_sandbox", 1)) and (is_owner or not c.get("sandbox_owner_only")),
        "allow_art": bool(c.get("allow_art", 1)),
        "allow_voice": bool(c.get("allow_voice", 1)),
        "allow_stickers": bool(c.get("allow_stickers", 1)),
        "toster_archive": ta_ok,
        "owner_only": bool(is_owner),
    }


def is_capability_available(
    spec: CapabilitySpec,
    availability: Optional[Mapping[str, bool]] = None,
) -> bool:
    if availability is None:
        return spec.availability_key not in ("toster_archive", "owner_only")
    if spec.category == "studio" and not availability.get("workspace", True):
        return False
    if spec.owner_only and not availability.get("owner_only", False):
        return False
    key = spec.availability_key
    if not key:
        return True
    return bool(availability.get(key, key not in ("toster_archive", "owner_only")))


def compact_signature(signature: str, *, max_params: int = 3) -> str:
    """Deterministic compact rendering of a full Python signature without losing parameter names."""
    sig = (signature or "").strip()
    if not sig or "(" not in sig or not sig.endswith(")"):
        return sig
    try:
        fn_def = ast.parse(f"def {sig}: pass").body[0]
    except SyntaxError:
        return sig
    if not isinstance(fn_def, ast.FunctionDef):
        return sig
    args = fn_def.args
    total = len(args.posonlyargs) + len(args.args) + len(args.kwonlyargs) + (1 if args.vararg else 0) + (1 if args.kwarg else 0)
    if total <= max_params:
        return sig

    rendered: list[str] = []
    pos_all = list(args.posonlyargs) + list(args.args)
    n_pos_no_def = len(pos_all) - len(args.defaults)
    for idx, arg in enumerate(pos_all):
        if len(rendered) >= max_params:
            break
        if idx >= n_pos_no_def:
            d_val = ast.unparse(args.defaults[idx - n_pos_no_def])
            rendered.append(f"{arg.arg}={d_val}")
        else:
            rendered.append(arg.arg)
    if len(rendered) < max_params and args.kwonlyargs:
        rendered.append("*")
        for kw_arg, kw_def in zip(args.kwonlyargs, args.kw_defaults):
            if len(rendered) >= max_params + 1:
                break
            if kw_def is not None:
                rendered.append(f"{kw_arg.arg}={ast.unparse(kw_def)}")
            else:
                rendered.append(kw_arg.arg)
    return f"{fn_def.name}({', '.join(rendered)}, ...)"


def iter_python_sdk_specs(
    *,
    availability: Optional[Mapping[str, bool]] = None,
    categorized_only: bool = False,
) -> list[CapabilitySpec]:
    out: list[CapabilitySpec] = []
    for spec in _SPECS:
        if "python" not in spec.transports:
            continue
        if categorized_only and not spec.category:
            continue
        if not is_capability_available(spec, availability):
            continue
        out.append(spec)
    return out


def render_python_sdk_catalog(
    *,
    availability: Optional[Mapping[str, bool]] = None,
    scope: str = "interactive",
    detail: str = "compact",
    rpc_limit: int = 80,
    batch_parallel: int = 6,
) -> str:
    """Render truthful Step-0 / help_api Python SDK catalog from CapabilitySpec filtered by chat context."""
    specs = iter_python_sdk_specs(availability=availability, categorized_only=True)
    lines: list[str] = ["Python SDK:"]
    for cat in SDK_CATEGORIES:
        cat_specs = [s for s in specs if s.category == cat]
        if not cat_specs:
            continue
        if detail == "full":
            items = []
            for s in cat_specs:
                sig = s.signature or f"{s.name}()"
                ret = f" -> {{{', '.join(s.returns)}}}" if len(s.returns) > 1 else (f" -> {s.returns[0]}" if s.returns else "")
                items.append(f"{sig}{ret}")
            lines.append(f"- {cat}: " + " · ".join(items))
        else:
            items = [compact_signature(s.signature or f"{s.name}()", max_params=3) for s in cat_specs]
            lines.append(f"{cat}: " + ", ".join(items))

    eff_scope = "project" if str(scope).strip().lower() == "project" else "interactive"
    footer = f"scope={eff_scope}, rpc={int(rpc_limit)}, batch_parallel={int(batch_parallel)}"
    if eff_scope == "project":
        footer += ", output_target=project, send_file=staged, telegram_delivery=finalizer"
    lines.append(footer)
    return "\n".join(lines)
