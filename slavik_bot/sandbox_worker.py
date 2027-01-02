"""
Persistent IPython REPL worker running INSIDE the locked-down Docker sandbox container.
Communicates with the trusted Slavik host process exclusively over stdio JSON-RPC.
No secrets, no network, no host filesystem access — every external capability routes
through explicit RPC calls to the host.

Protocol hygiene: the JSON-RPC channel lives on private duplicates of fd 0/1. The real fd 1 is pointed at
stderr and fd 0 at /dev/null, so `print` from subprocesses (ffmpeg, os.system), `os.write(1, ...)` or
`input()` in user code can no longer corrupt or hijack the protocol stream.
"""
from __future__ import annotations

import contextvars
import io
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
import traceback
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Optional

try:
    from . import capabilities as _cap_reg
    from .sandbox_video_helpers import SandboxVideoHelpersMixin, TavilySandboxClient, install_font_fallback
    from .sandbox_project import ProjectCheckMixin
    from .sandbox_audio_mashup import SandboxAudioMashupMixin
except ImportError:  # standalone container execution: python3 /app/sandbox_worker.py
    import capabilities as _cap_reg  # type: ignore[no-redef]
    from sandbox_video_helpers import SandboxVideoHelpersMixin, TavilySandboxClient, install_font_fallback  # type: ignore[no-redef]
    from sandbox_project import ProjectCheckMixin
    from sandbox_audio_mashup import SandboxAudioMashupMixin  # type: ignore[no-redef]

WORKSPACE = Path("/workspace")
SKILLS_DIR = Path("/skills")
STDOUT_CAP = 12000
STDERR_CAP = 4000
PROTOCOL_LINE_LIMIT = 8 * 1024 * 1024  # standalone worker, matches sandbox_repl


def _setup_protocol_channel() -> tuple[Any, Any]:
    in_fd = os.dup(0)
    out_fd = os.dup(1)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    os.dup2(2, 1)  # stray fd-1 output -> stderr pipe (drained by the host, never parsed as protocol)
    proto_in = os.fdopen(in_fd, "r", encoding="utf-8", errors="replace", newline="\n")
    proto_out = os.fdopen(out_fd, "w", encoding="utf-8", errors="replace", newline="\n")
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    sys.stdin = io.StringIO("")
    sys.stdout = os.fdopen(os.dup(1), "w", encoding="utf-8", errors="replace", buffering=1)
    sys.__stdin__ = sys.stdin
    sys.__stdout__ = sys.stdout
    return proto_in, proto_out


PROTO_IN: Any = None
PROTO_OUT: Any = None


def _send(obj: dict[str, Any]) -> None:
    if PROTO_OUT is None:
        return
    PROTO_OUT.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    PROTO_OUT.flush()


class CappedIO(io.TextIOBase):
    """In-memory text sink that keeps only the first `cap` chars (printing 1 GB no longer OOMs the REPL)."""

    def __init__(self, cap: int):
        super().__init__()
        self.cap = cap
        self._parts: list[str] = []
        self._size = 0
        self.dropped = 0

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        s = str(s)
        room = self.cap - self._size
        if room > 0:
            chunk = s[:room]
            self._parts.append(chunk)
            self._size += len(chunk)
        self.dropped += max(0, len(s) - max(room, 0))
        return len(s)

    def getvalue(self) -> str:
        val = "".join(self._parts)
        if self.dropped:
            val += f"\n…[вывод обрезан, ещё {self.dropped} символов]"
        return val


_EXEC_TOKEN_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("slavik_exec_token", default="")
_ACTIVE_EXEC_TOKENS: set[str] = set()
_ACTIVE_EXEC_THREAD_ID: int = 0
_EXEC_STATE_LOCK = threading.Lock()
_CURRENT_IS_OWNER: bool = False
_CURRENT_SDK_AVAILABILITY: Optional[dict[str, bool]] = None
_CURRENT_SCOPE_MODE: str = "interactive"
_RPC_LOCK = threading.Lock()


def _require_active_exec_token() -> str:
    """P1-16: Bind every RPC strictly to the active exec token AND main execution thread.
    Lingering background threads spawned in an earlier turn cannot hijack a later turn's exec_id."""
    tok = _EXEC_TOKEN_VAR.get("")
    tid = threading.get_ident()
    with _EXEC_STATE_LOCK:
        if not tok or tok not in _ACTIVE_EXEC_TOKENS or tid != _ACTIVE_EXEC_THREAD_ID:
            raise PermissionError(
                "RPC запрещён вне активного запуска/потока (фоновые потоки не наследуют exec_id; "
                "для параллельных вызовов используй api.batch([...]))"
            )
    return tok


def _terminate_child_processes() -> None:
    """Terminate lingering child processes spawned during an exec cell (best-effort)."""
    my_pid = os.getpid()
    try:
        proc_root = Path("/proc")
        if not proc_root.is_dir():
            return
        children: list[int] = []
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid <= 1 or pid == my_pid:
                continue
            try:
                status_txt = (entry / "status").read_text(encoding="utf-8", errors="ignore")
                for ln in status_txt.splitlines():
                    if ln.startswith("PPid:"):
                        if int(ln.split(":", 1)[1].strip()) == my_pid:
                            children.append(pid)
                        break
            except Exception:
                continue
        for cpid in children:
            try:
                os.kill(cpid, signal.SIGTERM)
            except OSError:
                pass
    except Exception:
        pass


def _rpc_call(method: str, **kwargs: Any) -> Any:
    """Invoke a host-side capability over the stdio JSON-RPC bridge, bound to the active exec token."""
    tok = _require_active_exec_token()
    req_id = uuid.uuid4().hex[:10]
    with _RPC_LOCK:
        _send({"type": "rpc", "exec_id": tok, "req_id": req_id, "method": method, "args": kwargs})
        while True:
            line = PROTO_IN.readline()
            if not line:
                raise RuntimeError("Host RPC channel closed")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("type") == "rpc_res" and msg.get("req_id") == req_id:
                if not msg.get("ok"):
                    raise RuntimeError(msg.get("error") or f"RPC {method} failed")
                return msg.get("result")


def _batch_error(index: int, status: str, reason: str) -> dict:
    return dict(ok=False, operation_ok=False, transport_ok=False, status=status,
                error=f"calls[{index}]: {reason}")


def _batch_frame(frame: dict) -> list[dict]:
    _send(frame)
    while True:
        line = PROTO_IN.readline()
        if not line:
            raise EOFError("Host RPC channel closed")
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("type") != "rpc_batch_res" or msg.get("req_id") != frame["req_id"]:
            continue
        if not msg.get("ok"):
            raise RuntimeError(msg.get("error") or "RPC batch failed")
        res = msg.get("results")
        return res if isinstance(res, list) else []


def _batch_item(item: Any) -> dict:
    if isinstance(item, dict) and item.get("method"):
        return {"method": str(item["method"]), "args": dict(item.get("args") or {})}
    if isinstance(item, (tuple, list)) and item:
        args = item[1] if len(item) >= 2 else {}
        if isinstance(args, dict):
            return {"method": str(item[0]), "args": args}
    raise ValueError("некорректный элемент батча")


def _rpc_batch(calls: list, *, max_concurrency: int = 6) -> list[dict[str, Any]]:
    """Split only at the stdio frame limit. The host owns the budget across frames."""
    tok = _require_active_exec_token()
    concurrency = max(1, min(6, int(max_concurrency if max_concurrency is not None else 6)))
    results = []
    with _RPC_LOCK:
        while len(results) < len(calls):
            start = len(results)
            frame = dict(type="rpc_batch", exec_id=tok, req_id=uuid.uuid4().hex[:10], calls=[],
                         offset=start, max_concurrency=concurrency)
            size = len(json.dumps(frame, ensure_ascii=False).encode()) + 1
            for i in range(start, len(calls)):
                try:
                    item = _batch_item(calls[i])
                    size += len(json.dumps(item, ensure_ascii=False, default=str).encode()) + (2 if i > start else 0)
                    if size > PROTOCOL_LINE_LIMIT:
                        raise ValueError("превышен размер строки RPC")
                except (TypeError, ValueError, RecursionError) as exc:
                    if i == start:
                        results.append(_batch_error(i, "not_started", str(exc)))
                    break
                frame["calls"].append(item)
            if not frame["calls"]:
                continue
            end = start + len(frame["calls"])
            try:
                rows = _batch_frame(frame)
            except (EOFError, OSError) as exc:
                # The in-flight frame might have committed mutations. Never resend it.
                results.extend(_batch_error(i, "uncertain" if i < end else "not_started", str(exc))
                               for i in range(start, len(calls)))
                break
            for j in range(end - start):
                if j < len(rows) and isinstance(rows[j], dict):
                    results.append(rows[j])
                else:
                    results.append(_batch_error(start+j, "uncertain", "отсутствует результат RPC"))
    return results


class _DeferProxy:
    """Deferred RPC call builder for `api.batch([api.defer.web_search(query=...), ...])`."""

    def __getattr__(self, method: str) -> Any:
        if method.startswith("_"):
            raise AttributeError(method)

        def _builder(**kwargs: Any) -> dict[str, Any]:
            return {"method": method, "args": kwargs}

        return _builder


class SlavikSandboxAPI(SandboxAudioMashupMixin, ProjectCheckMixin):
    """Capability-based SDK pre-loaded inside the persistent IPython REPL."""

    defer = _DeferProxy()

    @staticmethod
    def _workspace_dir() -> Path:
        return WORKSPACE

    @staticmethod
    def _rpc_invoke(method: str, **kwargs: Any) -> Any:
        return _rpc_call(method, **kwargs)

    def call(self, method: str, **kwargs: Any) -> Any:
        """Generic capability invocation by name (matches host Capability Registry)."""
        return _rpc_call(str(method), **kwargs)

    def batch(self, calls: list[Any], *, max_concurrency: int = 6) -> list[dict[str, Any]]:
        """Execute multiple RPC calls in input order; pure read-only calls run concurrently on the host (up to 6).
        Accepts tuples `(method, kwargs_dict)` or `api.defer.<method>(...)` objects.
        Returns one row per input: ok, transport_ok, operation_ok, status, result/error."""
        return _rpc_batch(list(calls or []), max_concurrency=max_concurrency)

    def batch_create(self, items, title="", plan_id=""):
        """Start a 1-based manifest. Returns a dict with batch_id and revision."""
        return _rpc_call("batch_create", items=list(items), title=title, plan_id=plan_id)

    def batch_record(self, batch_id, item_id, status, output_refs=None, metrics=None, error_code=None):
        """Record one attempt. completed / failed are reports, file sizes are measured by the host."""
        return _rpc_call("batch_record", batch_id=batch_id, item_id=item_id, status=status,
                         output_refs=output_refs, metrics=metrics, error_code=error_code)

    def batch_record_many(self, batch_id, records):
        """One atomic RPC for a sequence of dicts with item_id, status and optional output_refs/metrics/error_code."""
        return _rpc_call("batch_record_many", batch_id=batch_id, records=list(records))

    def batch_status(self, batch_id):
        """Read all indexed records and recheck /workspace files on the host."""
        return _rpc_call("batch_status", batch_id=batch_id)

    # --- AI & Generation ---
    def generate_image(
        self,
        prompt: str,
        refs: list[str] | None = None,
        use_prompt_master: bool = True,
        filename: str = "",
        edit_mode: bool = False,
        ref_notes: str = "",
        aspect_ratio: str = "",
    ) -> str:
        """Generate an image via Slavik's art pipeline (Prompt Master + refs + Visual QA). Returns /workspace path."""
        return str(
            _rpc_call(
                "generate_image",
                prompt=prompt,
                refs=list(refs or []),
                use_prompt_master=bool(use_prompt_master),
                filename=filename,
                edit_mode=bool(edit_mode),
                ref_notes=str(ref_notes or ""),
                aspect_ratio=str(aspect_ratio or ""),
            )
        )

    def vision(self, path_or_msg_id: str | int, question: str = "Подробно опиши изображение и текст на нём.") -> str:
        """Analyze an image from /workspace/<file> or a Telegram chat message #id using Vision LLM."""
        return str(_rpc_call("vision", target=path_or_msg_id, question=question))

    def inspect_image(
        self,
        path_or_msg_id: str | int,
        question: str = "Подробно опиши изображение: заголовок, цвета, легенду, цифры и текст.",
    ) -> str:
        """Alias for vision() — visually inspect a /workspace image or chat #msg_id."""
        return self.vision(path_or_msg_id, question=question)

    _DEJAVU_CMAP: Optional[set[int]] = None
    _DEJAVU_CMAP_LOADED: bool = False

    @classmethod
    def _get_dejavu_cmap(cls) -> Optional[set[int]]:
        if cls._DEJAVU_CMAP_LOADED:
            return cls._DEJAVU_CMAP
        cls._DEJAVU_CMAP_LOADED = True
        try:
            from fontTools.ttLib import TTFont

            for fp in (
                "/usr/local/lib/python3.12/site-packages/matplotlib/mpl-data/fonts/ttf/DejaVuSans.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            ):
                if Path(fp).is_file():
                    with TTFont(fp) as font:
                        cm = font.getBestCmap()
                        if cm:
                            cls._DEJAVU_CMAP = set(cm.keys())
                            break
        except Exception:
            cls._DEJAVU_CMAP = None
        return cls._DEJAVU_CMAP

    def clean_plot_label(self, text: str, max_len: int = 32, fallback: str = "") -> str:
        """Clean Telegram display names for matplotlib/DejaVu Sans using exact font glyph cmap + NFKC
        (turns Math-Bold '𝐅𝐚𝐥𝐜𝐨𝐧' -> 'Falcon', '𝔩𝔢𝔳𝔢𝔯' -> 'lever', strips runes/emojis/Zalgo so ZERO Glyph warnings occur!).
        If all characters are unsupported (e.g. `‌‌‎꧁`), falls back to cleaned `fallback` (such as `@username`) or 'user'."""
        cmap = self._get_dejavu_cmap()

        def _filter_str(raw: str) -> str:
            s = unicodedata.normalize("NFKC", str(raw or ""))
            chars = []
            for ch in s:
                cat = unicodedata.category(ch)
                if cat in ("Mn", "Me", "Cf", "Cs", "Co", "Cn"):
                    continue
                code = ord(ch)
                # Always drop dingbats/emoji symbols even if monochrome fallback exists, plus non-BMP
                if code >= 0xFE00 or (0x2600 <= code <= 0x27BF) or (0x2B00 <= code <= 0x2BFF):
                    continue
                if cmap is not None:
                    if code not in cmap:
                        continue
                else:
                    if code >= 0x2500:
                        continue
                chars.append(ch)
            return re.sub(r"\s+", " ", "".join(chars)).strip()

        cleaned = _filter_str(text)
        if not cleaned and fallback:
            cleaned = _filter_str(fallback)
        if not cleaned:
            cleaned = "user"
        lim = max(6, int(max_len or 32))
        if len(cleaned) > lim:
            return cleaned[: lim - 1].rstrip() + "…"
        return cleaned

    def llm(self, prompt: str, model: str = "", temperature: float = 0.4) -> str:
        """Ask Slavik's auxiliary LLM for summarization, translation, JSON extraction, or sub-reasoning."""
        return str(_rpc_call("llm", prompt=prompt, model=model, temperature=float(temperature)))

    # --- Web Search & Extraction (Pocket-DeepSeek Tavily Suite + Raw API) ---
    def web_search(
        self,
        query: str,
        topic: str = "general",
        time_range: str = "",
        max_results: int = 5,
        search_depth: str = "basic",
        include_domains: Optional[list[str]] = None,
        exclude_domains: Optional[list[str]] = None,
        include_images: bool = False,
        include_raw_content: bool = False,
        platform: str = "",
        mode: str = "fast",
        providers: Optional[list[str]] = None,
        read_top: int = 0,
    ) -> dict[str, Any]:
        """Search the web or social platforms (platform='web'|'x'|'instagram'|'tiktok'|'telegram'|'reddit'|'github')."""
        return _rpc_call(
            "web_search",
            query=query,
            topic=topic,
            time_range=time_range,
            max_results=int(max_results),
            search_depth=search_depth,
            include_domains=list(include_domains) if include_domains else None,
            exclude_domains=list(exclude_domains) if exclude_domains else None,
            include_images=bool(include_images),
            include_raw_content=bool(include_raw_content),
            platform=str(platform or ""),
            mode=str(mode or "fast"),
            providers=list(providers) if providers is not None else None,
            read_top=int(read_top or 0),
        )

    def tavily_api(self, endpoint: str, payload: Optional[dict[str, Any]] = None, **kwargs: Any) -> dict[str, Any]:
        """Direct raw access to Tavily Web Search API ('search'|'extract'|'crawl'|'map') via secure host RPC.
        Returns raw Tavily JSON dict (answer, results, raw_content, images, failed_results, response_time)."""
        body: dict[str, Any] = dict(payload) if isinstance(payload, dict) else {}
        if kwargs:
            body.update(kwargs)
        return _rpc_call("tavily_api", endpoint=str(endpoint), payload=body)

    def web_image_search(
        self,
        query: str,
        max_results: int = 6,
        source: str = "all",
        prefer_canon: bool = False,
        *,
        time_range: str = "",
        region: str = "",
        size: str = "",
        image_type: str = "",
        include_domains: Optional[list[str]] = None,
        exclude_domains: Optional[list[str]] = None,
        cursor: int = 0,
        image_providers: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Search safe images across web/social/pages/bing_images/ddgs_images/commons."""
        return _rpc_call(
            "web_image_search",
            query=query,
            max_results=int(max_results),
            source=str(source or "all"),
            prefer_canon=bool(prefer_canon),
            time_range=str(time_range or ""),
            region=str(region or ""),
            size=str(size or ""),
            image_type=str(image_type or ""),
            include_domains=list(include_domains) if include_domains else None,
            exclude_domains=list(exclude_domains) if exclude_domains else None,
            cursor=int(cursor or 0),
            image_providers=list(image_providers) if image_providers is not None else None,
        )

    def pinterest_search(self, query: str, max_results: int = 6) -> dict[str, Any]:
        """Public Pinterest search (returns direct i.pinimg.com URLs & titles; NSFW filtered)."""
        return _rpc_call("pinterest_search", query=query, max_results=int(max_results))

    def pinterest_board(self, board_or_url: str, max_results: int = 10) -> dict[str, Any]:
        """Read a public Pinterest board (user/board or URL) or extract a single pin (pin.it / pinterest.com/pin/...)."""
        return _rpc_call("pinterest_board", board_or_url=str(board_or_url), max_results=int(max_results))

    def web_inspect_image(self, url: str, question: str = "") -> str:
        """Download, safety-check (NSFW/extremism blocked), and visually inspect a web image URL."""
        return str(_rpc_call("web_inspect_image", url=url, question=question))

    def send_web_image(
        self,
        url: str = "",
        caption: str = "",
        save_to_vault: bool = False,
        title: str = "",
        tags: str = "",
        urls: list[str] | None = None,
    ) -> dict[str, Any]:
        """Safety-check and send 1 web image or 2..20 URLs (auto-chunked into <=10-photo albums; stages cleanly in background projects)."""
        kw: dict[str, Any] = dict(
            url=url,
            caption=caption,
            save_to_vault=bool(save_to_vault),
            title=title,
            tags=tags,
        )
        if urls is not None:
            kw["urls"] = list(urls)[:20]
        return _rpc_call("send_web_image", **kw)

    def list_project_artifacts(self) -> dict[str, Any]:
        """List registered artifacts of the current project session (artifact_id, path, kind, mime, author, work_url)."""
        return _rpc_call("list_project_artifacts")

    def check_chat_duplicates(self, items: list[str] | str, max_hamming: int = 5) -> dict[str, Any]:
        """Batch-check /workspace image paths or URLs against chat history (SHA-256 + perceptual dHash + URL) and each other."""
        arr = [items] if isinstance(items, str) else list(items)
        return _rpc_call("check_chat_duplicates", items=arr[:40], max_hamming=int(max_hamming))

    def save_web_image(self, url: str, title: str, tags: str = "", note: str = "") -> dict[str, Any]:
        """Safety-check (fail-closed NSFW/extremism filter) and save a web image to this chat's media vault."""
        return _rpc_call("save_web_image", url=url, title=title, tags=tags, note=note)

    def web_extract(
        self,
        urls: list[str] | str,
        extract_depth: str = "basic",
        format: str = "markdown",
        include_images: bool = False,
    ) -> dict[str, Any]:
        """Extract full markdown text from 1..5 URLs via Tavily Extract (up to 8000 chars/page, bypasses JS/CF)."""
        u_list = [urls] if isinstance(urls, str) else list(urls)
        return _rpc_call(
            "web_extract",
            urls=u_list[:5],
            extract_depth=str(extract_depth or "basic"),
            format=str(format or "markdown"),
            include_images=bool(include_images),
        )

    def web_digest_link(self, url: str, focus: str = "") -> str:
        """Digest a YouTube video (transcript), GitHub repo (README+meta), PDF, or article into 5 points + verdict."""
        return str(_rpc_call("web_digest_link", url=str(url), focus=str(focus or "")))

    def hybrid_search(
        self, query: str, kinds: Optional[list[str]] = None, limit: int = 10, topic_ids: Optional[Any] = None
    ) -> dict[str, Any]:
        """Hybrid eternal memory search (FTS5 BM25 + gemini-embedding-2 + gemini-decision-1 rerank) for THIS chat (supports topic_ids for forums)."""
        return _rpc_call(
            "hybrid_search",
            query=str(query),
            kinds=list(kinds) if kinds else None,
            limit=int(limit),
            topic_ids=topic_ids,
        )

    def get_tool_result(self, ref_key: str) -> str:
        """Retrieve a full compacted tool output handle (e.g. 'res#1') saved during this turn."""
        return str(_rpc_call("get_tool_result", ref_key=str(ref_key)))

    def propose_skill(self, slug: str, title: str, description: str, code_recipe: str) -> dict[str, Any]:
        """Save a reusable Python recipe as a skill draft for owner approval in Meta Astryx UI."""
        return _rpc_call(
            "propose_skill",
            slug=str(slug),
            title=str(title),
            description=str(description),
            code_recipe=str(code_recipe),
        )

    def web_crawl(self, url: str, instructions: str = "", max_depth: int = 2, limit: int = 8 ) -> dict[str, Any]:
        """Crawl a website section via Tavily (up to 8 pages, natural-language instructions)."""
        return _rpc_call(
            "web_crawl",
            url=url,
            instructions=instructions,
            max_depth=int(max_depth),
            limit=int(limit),
        )

    def web_map(self, url: str, instructions: str = "", max_depth: int = 2, limit: int = 40 ) -> dict[str, Any]:
        """Return URL sitemap (up to 40 URLs) of a website via Tavily Map."""
        return _rpc_call(
            "web_map",
            url=url,
            instructions=instructions,
            max_depth=int(max_depth),
            limit=int(limit),
        )

    def fetch_url(self, url: str) -> str:
        """Fetch raw cleaned text/JSON of a public URL (SSRF-guarded)."""
        return str(_rpc_call("fetch_url", url=url))

    # --- Telegram Chat Inspection, Forum Topics & History ---
    def chat_topics(self, limit: int = 40) -> list[dict[str, Any]]:
        """List supergroup forum topics ([{topic_id, title, top_message, closed, pinned}]) for selective multi-topic reads."""
        return _rpc_call("chat_topics", limit=int(limit))

    def chat_search(
        self,
        query: str = "",
        sender: str = "",
        media_filter: str = "all",
        limit: int = 100,
        queries: Optional[list[str]] = None,
        before_id: int = 0,
        min_id: int = 0,
        reverse: bool = False,
        deep: bool = False,
        date_from: str = "",
        date_to: str = "",
        period: str = "",
        exact: bool = False,
        case_sensitive: bool = False,
        regex: bool = False,
        topic_ids: Optional[Any] = None,
    ) -> list[dict[str, Any]]:
        """Full-history server + regex/date-range/sender/multi-topic search over real Telegram chat history (up to 2000 hits, UTC+5)."""
        return _rpc_call(
            "chat_search",
            query=query,
            queries=queries,
            before_id=int(before_id or 0),
            min_id=int(min_id or 0),
            reverse=bool(reverse),
            deep=bool(deep),
            sender=sender,
            media_filter=media_filter,
            limit=int(limit),
            date_from=date_from,
            date_to=date_to,
            period=period,
            exact=bool(exact),
            case_sensitive=bool(case_sensitive),
            regex=bool(regex),
            topic_ids=topic_ids,
        )

    def count_mentions(
        self,
        query: str = "",
        *,
        queries: Optional[list[str]] = None,
        topic_ids: Any = "all",
        sender: str = "",
        max_scan: int = 3000,
    ) -> dict[str, Any]:
        """Fast exact mention counter across whole chat / all forum topics (returns total, per-sender top, per-topic top, samples)."""
        return _rpc_call(
            "count_mentions",
            query=str(query or ""),
            queries=queries,
            topic_ids=topic_ids,
            sender=str(sender or ""),
            max_scan=int(max_scan),
        )

    def check_my_quota(self, target_user: str = "sender") -> str:
        """Read-only check of remaining message/art limits for current sender (or target_user) and chat daily budget."""
        return _rpc_call("check_my_quota", target_user=str(target_user or "sender"))

    def chat_context(self, msg_id: int, before: int = 8, after: int = 8) -> list[dict[str, Any]]:
        """Read surrounding real messages before & after #msg_id in this chat (survives deleted msg gaps, up to 30 each)."""
        return _rpc_call("chat_context", msg_id=int(msg_id), before=int(before), after=int(after))

    def chat_semantic_search(
        self,
        query: str,
        limit: int = 600,
        period: str = "recent",
        date_from: str = "",
        date_to: str = "",
        sender: str = "",
        topic_ids: Optional[Any] = None,
    ) -> str:
        """Gemini Decision 1 Scout semantic search over up to 1500 real Telegram messages + all-time candidates (supports topic_ids)."""
        return str(
            _rpc_call(
                "chat_semantic_search",
                query=query,
                limit=int(limit),
                period=str(period or "recent"),
                date_from=str(date_from or ""),
                date_to=str(date_to or ""),
                sender=str(sender or ""),
                topic_ids=topic_ids,
            )
        )

    # --- Media, Avatars & Sending to THIS Chat ---
    def download_chat_media(self, msg_id: int, filename: str = "", *, offset: int = 0, length: int = 0) -> str:
        """Download media, or a byte window of a Telegram document, to /workspace."""
        window = {"offset": int(offset), "length": int(length)} if offset or length else {}
        return str(_rpc_call("download_chat_media", msg_id=int(msg_id), filename=filename, **window))

    def list_avatars(self, user_ref="sender", limit=12, cursor=""):
        return _rpc_call("list_avatars", user_ref=user_ref, limit=limit, cursor=cursor)

    def download_avatar(self, user_ref="sender", index=0, ref="", filename="") -> str:
        if isinstance(index, str) and not index.isdecimal() and not filename and not ref:
            filename, index = index, 0  # legacy positional filename
        return _rpc_call("download_avatar", user_ref=user_ref, index=index, ref=ref, filename=filename)

    def download_avatars(self, refs):
        return _rpc_call("download_avatars", refs=list(refs))

    def make_ref_board(self, refs, labels=None, layout="row", tile_px=0, output=""):
        return _rpc_call("make_ref_board", refs=list(refs), labels=labels, layout=layout, tile_px=tile_px, output=output)

    @staticmethod
    def _preflight_image_check(path: str) -> Optional[str]:
        """Fast <15ms local sanity check before sending a rendered chart/card: detects empty, corrupt, or blank images."""
        try:
            p = Path(str(path))
            if not p.is_absolute():
                p = WORKSPACE / p
            if not p.is_file():
                return None
            if p.stat().st_size < 120:
                return f"Подозрительно маленький файл изображения ({p.stat().st_size} байт)."
            if p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
                return None
            from PIL import Image, ImageStat

            with Image.open(p) as im:
                w, h = im.size
                if w < 32 or h < 32:
                    return f"Слишком маленькое разрешение ({w}x{h})."
                rgb = im.convert("RGB")
                st = ImageStat.Stat(rgb)
                if max(st.stddev or [0.0]) < 1.2:
                    return f"Картинка {p.name} выглядит почти однотонной/пустой (stddev={max(st.stddev):.2f}) — проверь рендер!"
        except Exception:
            return None
        return None

    @staticmethod
    def _check_artifact(path):
        """Decode submitted media inside the worker with no network access."""
        import subprocess

        p = (WORKSPACE / str(path)).resolve()
        ext = p.suffix.lower()
        if ext not in (".svg", ".mp4", ".mov", ".mkv", ".webm"):
            return {}
        if not (p.is_relative_to(WORKSPACE.resolve()) or p.is_relative_to("/artifacts")) or not p.is_file():
            raise ValueError("Проверь путь к файлу в рабочей папке")

        def run(*cmd):
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=12)
            if proc.returncode:
                raise ValueError("Файл не отправлен. Проверь рендер или кодек. " +
                                 proc.stderr.decode(errors="replace")[:260])
            return proc.stdout

        if ext == ".svg":
            from PIL import Image
            raw = run("rsvg-convert", "-w", "768", "-h", "768", "-a", str(p))
            with Image.open(io.BytesIO(raw)) as img:
                img.load()
                if not img.convert("RGBA").getbbox():
                    raise ValueError("SVG полностью прозрачен. Проверь viewBox, координаты и заливку.")
                return {"rendered": list(img.size)}
        meta = json.loads(run("ffprobe", "-v", "error", "-select_streams", "v:0",
                              "-show_entries", "stream=codec_name,width,height:format=duration",
                              "-of", "json", str(p)))
        duration = float(meta.get("format", {}).get("duration") or 0)
        if not meta.get("streams") or duration <= 0:
            raise ValueError("У видео нет видеодорожки или длительности. Пересобери файл.")
        frames = []
        for moment in (0, duration * .5, duration * .9):
            frame = run("ffmpeg", "-v", "error", "-ss", str(moment), "-i", str(p), "-frames:v", "1",
                        "-vf", "scale=160:-2", "-f", "image2pipe", "-vcodec", "png", "-")
            if frame:
                frames.append(round(moment, 2))
        if not frames:
            raise ValueError("Кадры не читаются. Проверь кодек и длительность.")
        return {"seconds": duration, "frames_decoded": frames, "video": meta["streams"][0]}

    def send_photo(self, path: str, caption: str = "", reply_to: int = 0, replace_msg_id: int = 0) -> dict[str, Any]:
        """Send an image from /workspace to the current chat (runs quick local visual preflight).
        Pass replace_msg_id to replace the media inside your own already-sent message instead of posting a duplicate."""
        warn = self._preflight_image_check(path)
        res = _rpc_call(
            "send_photo",
            path=str(path),
            caption=str(caption),
            reply_to=int(reply_to or 0),
            replace_msg_id=int(replace_msg_id or 0),
        )
        if warn and isinstance(res, dict):
            res["preflight_warning"] = warn
        return res

    def send_file(
        self,
        path: str,
        caption: str = "",
        voice_note: bool = False,
        filename: str = "",
        as_gif: bool = False,
        title: str = "",
        performer: str = "",
        reply_to: int = 0,
        replace_msg_id: int = 0,
    ) -> dict[str, Any]:
        """Send any file (image, PDF, GIF, video, audio, zip) from /workspace to the current chat.
        Pass as_gif=True for a silent H.264 MP4 (-an -pix_fmt yuv420p) to display it as a native looping Telegram GIF.
        Pass replace_msg_id to replace the file inside your own already-sent message instead of posting a duplicate."""
        checked = self._check_artifact(path)
        result = _rpc_call(
            "send_file",
            path=str(path),
            caption=str(caption),
            voice_note=bool(voice_note),
            filename=str(filename or ""),
            as_gif=bool(as_gif),
            title=str(title or ""),
            performer=str(performer or ""),
            reply_to=int(reply_to or 0),
            replace_msg_id=int(replace_msg_id or 0),
        )
        if checked and isinstance(result, dict):
            result["preflight"] = checked
        return result

    def tts_to_files(self, items, concurrency=3, workspace_only=False):
        """One host RPC per batch inside the sandbox."""
        if not _ACTIVE_EXEC_THREAD_ID:
            return super().tts_to_files(items, concurrency, workspace_only)
        return self._rpc_invoke("tts_to_files", items=items, concurrency=concurrency, workspace_only=workspace_only)

    def send_voice(
        self,
        text: str,
        voice_id: str = "",
        style: str = "",
        scene: str = "",
        pace: str = "",
        accent: str = "",
        speakers: Optional[list[dict[str, str]]] = None,
    ) -> dict[str, Any]:
        """Synthesize voice note (Fish Audio s3-pro-free / Gemini TTS; supports audio tags & multi-voice speakers)."""
        return _rpc_call(
            "send_voice",
            text=str(text),
            voice_id=str(voice_id or ""),
            style=str(style or ""),
            scene=str(scene or ""),
            pace=str(pace or ""),
            accent=str(accent or ""),
            speakers=speakers,
        )

    def send_sticker(
        self, doc_id: int = 0, query: str = "", emoji: str = "", pack: str = "",
        kind: str = "sticker", live_search: bool = False, caption: str = "",
    ) -> dict[str, Any]:
        """Send an approved sticker or GIF (kind='gif') from Slavik's library or live Telegram search."""
        return _rpc_call(
            "send_sticker", doc_id=int(doc_id or 0), query=str(query or ""), emoji=str(emoji or ""),
            pack=str(pack or ""), kind=str(kind or "sticker"), live_search=bool(live_search), caption=str(caption or ""),
        )

    def send_sticker_file(self, path: str) -> dict[str, Any]:
        """Send a custom 512x512 WebP sticker created in /workspace as a Telegram sticker (MediaEgressGate-checked)."""
        return _rpc_call("send_sticker_file", path=str(path))

    def react(self, msg_id: int, emoji: str = "👍", remove: bool = False) -> dict[str, Any]:
        """React to a message in the current chat (or remove own reaction with remove=True)."""
        return _rpc_call("react", msg_id=int(msg_id), emoji=str(emoji or ""), remove=bool(remove))

    def delete_my_message(
        self, msg_ids: Optional[list[int]] = None, last_n: int = 1, query: str = "", move_to_topic: int = 0
    ) -> dict[str, Any]:
        return _rpc_call("delete_my_message", msg_ids=msg_ids, last_n=int(last_n), query=str(query or ""), move_to_topic=int(move_to_topic or 0))

    def send_quote(self, text: str, reply_to: Optional[int] = None, quote_text: str = "") -> dict[str, Any]:
        return _rpc_call("send_quote", text=text, reply_to=reply_to, quote_text=quote_text)

    def send_message(self, text: str, reply_to: Optional[int] = None, quote_text: str = "") -> dict[str, Any]:
        """Send a text message (optionally with native Telegram partial quote) to the current chat."""
        return _rpc_call("send_quote", text=text, reply_to=reply_to, quote_text=quote_text)

    def reply_to_message(
        self,
        text: str,
        message_id: Optional[int | str] = None,
        target_user: str = "",
        quote_text: str = "",
    ) -> dict[str, Any]:
        """Reply DIRECTLY to a specific #msg_id, 'replied', or the latest message of target_user in THIS chat."""
        return _rpc_call(
            "reply_to_message",
            text=str(text),
            message_id=message_id,
            target_user=str(target_user or ""),
            quote_text=str(quote_text or ""),
        )

    def find_chat_references(
        self,
        query: str,
        sender: str = "",
        media_kind: str = "all",
        limit: int = 5,
        topic_ids: Optional[Any] = None,
        appearance: str = "",
        include_self_generated: bool = True,
        ref_type: str = "any",
        verify_canon: bool = False,
    ) -> list[dict[str, Any]]:
        """Search visual references (stickers/photos/memes) in THIS chat's gallery and history (supports topic_ids for forums)."""
        return _rpc_call(
            "find_chat_references",
            query=str(query),
            sender=str(sender or ""),
            media_kind=str(media_kind or "all"),
            limit=int(limit),
            topic_ids=topic_ids,
            appearance=str(appearance or ""),
            include_self_generated=bool(include_self_generated),
            ref_type=str(ref_type or "any"),
            verify_canon=bool(verify_canon),
        )

    def chat_read_history(
        self,
        mode: str = "oldest",
        limit: int = 30,
        after_id: int = 0,
        before_id: int = 0,
        date_from: str = "",
        date_to: str = "",
        period: str = "",
        sender: str = "",
        order: str = "",
        include_service: bool = False,
        topic_ids: Optional[Any] = None,
    ) -> list[dict[str, Any]]:
        """Read any slice of THIS chat's Telegram history ('oldest' from #1, 'latest', or 'range'; supports topic_ids)."""
        return _rpc_call(
            "chat_read_history",
            mode=str(mode or "oldest"),
            limit=int(limit),
            after_id=int(after_id or 0),
            before_id=int(before_id or 0),
            date_from=str(date_from or ""),
            date_to=str(date_to or ""),
            period=str(period or ""),
            sender=str(sender or ""),
            order=str(order or ""),
            include_service=bool(include_service),
            topic_ids=topic_ids,
        )

    def edit_my_message(self, msg_id: int, text: str) -> dict[str, Any]:
        """Edit one of Slavik's OWN messages in the current chat."""
        return _rpc_call("edit_my_message", msg_id=int(msg_id), text=str(text))

    def send_poll(
        self,
        question: str,
        options: list[str],
        anonymous: bool = False,
        multiple_choice: bool = False,
        quiz_correct_index: Optional[int] = None,
        explanation: str = "",
    ) -> dict[str, Any]:
        """Create a native Telegram poll or quiz in the current chat (2..10 options)."""
        return _rpc_call(
            "send_poll",
            question=str(question),
            options=[str(o) for o in (options or [])],
            anonymous=bool(anonymous),
            multiple_choice=bool(multiple_choice),
            quiz_correct_index=quiz_correct_index,
            explanation=str(explanation or ""),
        )

    def send_album(
        self,
        paths: list[str],
        caption: str = "",
        titles: Optional[list[str]] = None,
        performer: str = "",
    ) -> dict[str, Any]:
        """Send 2..10 homogeneous photos/videos OR 2..10 audio tracks (native Telegram inline audio playlist) as ONE album."""
        for path in paths or []:
            self._check_artifact(path)
        kw: dict[str, Any] = dict(paths=[str(x) for x in (paths or [])], caption=str(caption or ""))
        if titles is not None:
            kw["titles"] = [str(t) for t in titles]
        if performer:
            kw["performer"] = str(performer)
        return _rpc_call("send_album", **kw)

    def send_dice(self, emoji: str = "🎲") -> dict[str, Any]:
        """Roll a native Telegram animated dice/darts/basketball/football/bowling/slots (🎲🎯🏀⚽🎳🎰) and get its real value."""
        return _rpc_call("send_dice", emoji=str(emoji or "🎲"))

    # --- Full Read-Only Chat Inspection (strictly scoped to THIS chat_id!) ---
    def compare_records(self, rows, *, entity, feature, value=None, period=None, source=None,
                        focus=None, universe=None, features=None):
        """Compare dict rows by entity, feature and optional period (column names).
        value column: True/False, category or None=unknown. Without value, rows mean presence.
        source column: IDs or URLs. focus selects a subgroup; universe includes unobserved entities.
        features adds expected features. Returns all observations, disagreements, outsiders,
        explicit negatives and missing cells separately. Period labels are independent.
        """
        from collections import defaultdict
        records = defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))
        people = dict.fromkeys(universe or ())
        targets = dict.fromkeys(focus or ())
        people.update(targets)
        columns = dict.fromkeys(features or ())
        skipped = 0
        n = 0
        for row in rows:
            n += 1
            person, trait = row[entity], row[feature]
            when = row[period] if period else None
            if person is None or trait is None or (period and when is None):
                skipped += 1
                continue
            people[person] = columns[trait] = None
            v = row[value] if value else True
            ref = row[source] if source else None
            cell = records[when][trait][person]
            item = cell.setdefault((type(v), v), dict(value=v, count=0, sources={}))
            item["count"] += 1
            if ref is not None:
                item["sources"][ref] = None

        def group(cells, members):
            out = dict(yes=[], no=[], unknown=[], missing=[], conflicts=[], categories=[])
            for who in members:
                if who not in cells:
                    out["missing"].append(who)
                    continue
                vs = [v for _, v in cells[who] if v is not None]
                key = ("conflicts" if len(vs) > 1 else "unknown" if not vs else
                       "yes" if vs[0] is True else "no" if vs[0] is False else "categories")
                out[key].append(who)
            return out

        selected = targets if focus is not None else people
        others = [p for p in people if p not in selected]
        result = []
        for label, traits in (records.items() if records else [(None, {})]):
            for trait in columns:
                cells = traits.get(trait, {})
                evidence = [dict(entity=p, **{**item, "sources": list(item["sources"])})
                            for p, vals in cells.items() for item in vals.values()]
                result.append(dict(period=label, feature=trait, focus=group(cells, selected),
                                   outside=group(cells, others), observations=evidence))
        return dict(rows=n, skipped=skipped, entities=len(people), comparisons=result)

    def chat_sql(self, sql: str, params: Optional[list[Any]] = None, limit: int = 200) -> dict[str, Any]:
        """Run a fast, read-only SQL SELECT query over this chat's local history view `chat_messages` (~10ms over 300k msgs!).
        Columns: msg_id, ts, date_local, sender_id, sender_name, sender_username, reply_to_msg_id, text, media_type, media_desc, is_bot, thread_id."""
        return _rpc_call("chat_sql", sql=str(sql), params=list(params or ()), limit=int(limit or 200))

    def live_quote(
        self,
        symbols: list[str] | str = "",
        history_days: int = 0,
        weather_city: str = "",
        timezone_name: str = "",
    ) -> dict[str, Any]:
        """Query deterministic live FX (USD/KZT, EUR/KZT, USD/RUB), Crypto (BTC/USD, ETH/USD, TON/USD), Weather, or IANA time."""
        syms = [symbols] if isinstance(symbols, str) and symbols.strip() else list(symbols or ())
        return _rpc_call(
            "live_quote",
            symbols=syms,
            history_days=int(history_days or 0),
            weather_city=str(weather_city or ""),
            timezone=str(timezone_name or ""),
        )

    def chat_recent(
        self,
        limit: int = 100,
        offset_id: int = 0,
        min_id: int = 0,
        reverse: bool = False,
        sender: str = "",
        topic_ids: Optional[Any] = None,
    ) -> list[dict[str, Any]]:
        """Fetch up to 15000 messages directly from Telegram (supports offset_id, min_id, reverse=True from #1, sender, topic_ids)."""
        return _rpc_call(
            "chat_recent",
            limit=int(limit),
            offset_id=int(offset_id or 0),
            min_id=int(min_id or 0),
            reverse=bool(reverse),
            sender=str(sender or ""),
            topic_ids=topic_ids,
        )

    def chat_oldest(
        self,
        limit: int = 30,
        after_id: int = 0,
        sender: str = "",
        include_service: bool = False,
        topic_ids: Optional[Any] = None,
    ) -> list[dict[str, Any]]:
        """Instantly fetch the earliest messages of THIS chat starting from #1 (or after_id) in chronological order (supports topic_ids)."""
        return _rpc_call(
            "chat_oldest",
            limit=int(limit),
            after_id=int(after_id or 0),
            sender=str(sender or ""),
            include_service=bool(include_service),
            topic_ids=topic_ids,
        )

    def chat_history_by_date(
        self,
        period: str = "",
        date_from: str = "",
        date_to: str = "",
        max_messages: int = 2000,
        offset_id: int = 0,
        min_id: int = 0,
        reverse: bool = False,
        sender: str = "",
        topic_ids: Optional[Any] = None,
    ) -> list[dict[str, Any]]:
        """Fetch up to 15000 messages for a period or arbitrary date_from..date_to range (UTC+5; uses instant local DB fast-path when covered, else Telegram API)."""
        return _rpc_call(
            "chat_history_by_date",
            period=str(period or ""),
            date_from=str(date_from or ""),
            date_to=str(date_to or ""),
            max_messages=int(max_messages),
            offset_id=int(offset_id or 0),
            min_id=int(min_id or 0),
            reverse=bool(reverse),
            sender=str(sender or ""),
            topic_ids=topic_ids,
        )

    def chat_get_message(self, msg_id: int) -> dict[str, Any]:
        """Fetch full details of a specific message #msg_id in THIS chat."""
        return _rpc_call("chat_get_message", msg_id=int(msg_id))

    def chat_pinned(self, limit: int = 10) -> list[dict[str, Any]]:
        """Read pinned messages of THIS chat."""
        return _rpc_call("chat_pinned", limit=int(limit))

    def chat_info(self) -> dict[str, Any]:
        """Get metadata, description, member count, rights, and quotas of THIS chat."""
        return _rpc_call("chat_info")

    def chat_members(self, query: str = "", limit: int = 50, admins_only: bool = False) -> list[dict[str, Any]]:
        """List/search members of THIS chat WITH real roles (is_admin, role='creator'|'admin'|'member', custom_title, anonymous)."""
        return _rpc_call("chat_members", query=str(query or ""), limit=int(limit), admins_only=bool(admins_only))

    def chat_admins(self, limit: int = 50) -> list[dict[str, Any]]:
        """List admins & creator of THIS chat (includes custom_title and anonymous flag)."""
        return _rpc_call("chat_admins", limit=int(limit))

    def get_user_info(self, target: str | int = "sender") -> dict[str, Any]:
        """Get profile, bio, dossier, and quota info of a member in THIS chat."""
        return _rpc_call("get_user_info", target=target)

    # --- Files, Audio, Stickers, Memory Palace & Agenda ---
    def fetch_file(self, url: str, filename: str = "", referer: str = "", allow_html: bool = False) -> str:
        """SSRF-safe download of ANY public file from the internet (PDF, ZIP, APK, MP3, DOCX, GitHub release,
        images, etc., up to 48 MB, auto-detects filename from Content-Disposition/URL) straight into /workspace."""
        return _rpc_call(
            "fetch_file",
            url=str(url),
            filename=str(filename or ""),
            referer=str(referer or ""),
            allow_html=bool(allow_html),
        )

    def download_file(self, url: str, filename: str = "", referer: str = "", allow_html: bool = False) -> str:
        """Alias for fetch_file(): download ANY public file from the internet (up to 48 MB) into /workspace."""
        return self.fetch_file(url=url, filename=filename, referer=referer, allow_html=allow_html)

    def download_gallery(self, url: str, max_items: int = 10, out_dir: str = "/workspace/gallery") -> dict[str, Any]:
        """Download up to 20 original images/media from 350+ gallery & art sites (Pixiv, Danbooru, Gelbooru,
        DeviantArt, ArtStation, Pinterest, Imgur, Tumblr, Reddit, MangaDex, X/Twitter, Instagram, Wikimedia)
        via gallery-dl into /workspace, ready for send_album()."""
        return _rpc_call("download_gallery", url=str(url or ""), max_items=int(max_items or 10), out_dir=str(out_dir or "/workspace/gallery"))

    def transcribe_audio(self, path_or_msg_id: str | int) -> str:
        """Transcribe a voice/audio message #msg_id in THIS chat or an audio file in /workspace."""
        return _rpc_call("transcribe_audio", target=path_or_msg_id)

    def media_index(self, source: str | int) -> dict[str, Any]:
        """Background-index a long video/stream (URL or chat #msg_id): audio → 10-min slices → text. Poll media_status()."""
        return _rpc_call("media_index", source=str(source))

    def media_status(self, source_key: str) -> dict[str, Any]:
        """Indexing progress: queued|downloading|slicing|transcribing|done|error + chunks_done/chunks_total."""
        return _rpc_call("media_status", source_key=source_key)

    def media_find(self, source_key: str, query: str, top: int = 3) -> dict[str, Any]:
        """Find moments by meaning; best hit refined to ±1 min → {moments: [{start, end, start_ts, quote, link}]}."""
        return _rpc_call("media_find", source_key=source_key, query=query, top=int(top))

    def media_clip(self, source_key: str, start: float, end: float, filename: str = "") -> dict[str, Any]:
        """Cut [start, end] s (≤90s) into an MP4 in /workspace; send it yourself (send_file/send_album)."""
        return _rpc_call("media_clip", source_key=source_key, start=float(start), end=float(end), filename=filename)

    def list_stickers(self, query: str = "", limit: int = 25) -> list[dict[str, Any]]:
        """Search Slavik's approved sticker library to get doc_id for send_sticker(doc_id)."""
        return _rpc_call("list_stickers", query=str(query or ""), limit=int(limit))

    def search_palace(self, query: str = "", limit: int = 10) -> list[dict[str, Any]]:
        """Search Slavik's Memory Palace drawers for THIS chat."""
        return _rpc_call("search_palace", query=str(query or ""), limit=int(limit))

    def save_palace(
        self,
        hall: str,
        quote: str,
        room: str = "general",
        keywords: str = "",
        salience: int = 6,
    ) -> dict[str, Any]:
        """Store a notable fact/event/meme/promise/open_loop into THIS chat's Memory Palace."""
        return _rpc_call(
            "save_palace",
            hall=str(hall),
            quote=str(quote),
            room=str(room or "general"),
            keywords=str(keywords or ""),
            salience=int(salience),
        )

    def schedule_followup(self, about: str, delay_minutes: int = 60, target_user: str = "", when: str = "") -> dict[str, Any]:
        """Schedule a proactive follow-up reminder in THIS chat (supports Russian natural dates via `when`, e.g. 'завтра в 10:00', 'каждый день 09:00')."""
        return _rpc_call(
            "schedule_followup",
            about=str(about),
            delay_minutes=int(delay_minutes),
            target_user=str(target_user or ""),
            when=str(when or ""),
        )

    def manage_self_settings(
        self,
        action: str,
        target: str = "",
        reason: str = "",
        settings: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Owner-only (Embro) self-management: ignore_add, ignore_remove, ignore_list, update_chat, update_global, get_settings."""
        return _rpc_call(
            "manage_self_settings",
            action=str(action),
            target=str(target or ""),
            reason=str(reason or ""),
            settings=settings,
        )

    # --- Universal Media Vault & Living Memory ---
    def save_media(self, source: int | str, title: str, tags: str = "", note: str = "") -> dict[str, Any]:
        """Save ANY chat message media (#msg_id) or /workspace file path to Slavik's permanent Media Vault."""
        return _rpc_call("save_media", source=source, title=title, tags=tags, note=note)

    def list_media(self, query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        """Browse or search Slavik's Media Vault."""
        return _rpc_call("list_media", query=query, limit=int(limit))

    def send_saved_media(self, media_id: int, caption: str = "") -> dict[str, Any]:
        """Send a previously saved item from Slavik's Media Vault into the current chat."""
        return _rpc_call("send_saved_media", media_id=int(media_id), caption=str(caption))

    def remember_user(self, target: str | int, fact: str) -> dict[str, Any]:
        """Immediately record a verified neutral fact about a chat participant."""
        return _rpc_call("remember_user", target=target, fact=fact)

    def get_dossier(self, target: str | int) -> dict[str, Any]:
        """Read a participant's dossier (facts, portrait, structured sections/preferences/boundaries)."""
        return _rpc_call("get_dossier", target=target)

    def dossier(self, action: str = "read", **kwargs: Any) -> dict[str, Any]:
        """Full structured dossier tool (action='read'|'list'|'update'|'remove_field'|'link')."""
        return _rpc_call("dossier", action=str(action or "read"), **kwargs)

    def reverse_image_search(
        self,
        *,
        source_msg_id: int = 0,
        media_id: int = 0,
        file_path: str = "",
        image_url: str = "",
        providers: Optional[list[str]] = None,
        crop: Optional[list[float]] = None,
        regions: Optional[list[dict[str, Any]]] = None,
        frame_secs: Optional[list[float]] = None,
        max_results: int = 8,
    ) -> dict[str, Any]:
        """Reverse image/video-keyframe search (Yandex, SauceNAO, Ascii2D color+bovw, IQDB, trace.moe)."""
        return _rpc_call(
            "reverse_image_search",
            source_msg_id=int(source_msg_id or 0),
            media_id=int(media_id or 0),
            file_path=str(file_path or ""),
            image_url=str(image_url or ""),
            providers=list(providers) if providers is not None else None,
            crop=list(crop) if crop is not None else None,
            regions=list(regions) if regions is not None else None,
            frame_secs=list(frame_secs) if frame_secs is not None else None,
            max_results=int(max_results or 8),
        )

    def identify_audio(self, target: str | int) -> dict[str, Any]:
        """Identify music/song in a /workspace file or chat #msg_id via Shazam."""
        return _rpc_call("identify_audio", target=target)

    def video_search(self, query: str, max_results: int = 5, platform: str = "youtube") -> dict[str, Any]:
        """Search YouTube/video platforms via yt-dlp with full metadata (title, channel, duration, url, views)."""
        return _rpc_call("video_search", query=str(query or ""), max_results=int(max_results or 5), platform=str(platform or "youtube"))

    def chat_analytics(self, **kwargs: Any) -> str:
        """Run chat analytics (period, target_user, terms, top_n, date_from, date_to, include_bots)."""
        return str(_rpc_call("chat_analytics", **kwargs))

    def style_consult(
        self,
        mode: str = "theory",
        *,
        facts: str = "",
        draft: str = "",
        goal: str = "",
        intensity: str = "balanced",
    ) -> str:
        """Consult Slavik's Helium/GLM advisors (mode='theory'|'world'|'creative'|'intent'|'style'|'muse')."""
        return str(
            _rpc_call(
                "style_consult",
                mode=str(mode or "theory"),
                facts=str(facts or ""),
                draft=str(draft or ""),
                goal=str(goal or ""),
                intensity=str(intensity or "balanced"),
            )
        )

    def save_memory(
        self, title: str, content: str, aliases: str = "", slug: str = "", image_path: str = "", scope: str = "chat"
    ) -> dict[str, Any]:
        """Save a durable memory/meme/lore entry (optionally with an image from /workspace)."""
        return _rpc_call(
            "save_memory",
            title=title,
            content=content,
            aliases=aliases,
            slug=slug,
            image_path=image_path,
            scope=scope,
        )

    def search_memory(self, query: str) -> dict[str, Any]:
        """Search across Fandom/Lore notes, user dossiers, and Media Vault."""
        return _rpc_call("search_memory", query=query)

    # --- Local convenience helpers (no RPC unless sending) ---
    def ls(self, path: str = "/workspace") -> list[str]:
        """List files in /workspace (or a sub-folder) with human-readable sizes."""
        base = Path(path)
        out = []
        for p in sorted(base.rglob("*") if base.is_dir() else [base]):
            if p.is_symlink() or not p.is_file():
                continue
            sz = p.stat().st_size
            human = f"{sz / 1_048_576:.1f} MB" if sz >= 1_048_576 else (f"{sz / 1024:.0f} KB" if sz >= 1024 else f"{sz} B")
            out.append(f"{p.relative_to(base) if base.is_dir() else p.name}  ({human})")
        return out

    def save_image(self, fig_or_img: Any = None, filename: str = "", dpi: int = 150) -> dict[str, Any]:
        """Save a matplotlib Figure, PIL.Image, or numpy ndarray strictly LOCALLY into /workspace (NEVER sends to Telegram)."""
        target = fig_or_img
        name = filename or f"_preview_{uuid.uuid4().hex[:6]}.png"
        dest = WORKSPACE / Path(name).name
        if target is None or (hasattr(target, "savefig") and callable(target.savefig)):
            import matplotlib.pyplot as plt

            fig = target if target is not None else plt.gcf()
            fig.savefig(dest, dpi=int(dpi), bbox_inches="tight")
            plt.close(fig)
        elif hasattr(target, "save") and callable(target.save):
            img = target
            if getattr(img, "mode", "RGB") not in ("RGB", "RGBA", "L"):
                img = img.convert("RGBA")
            img.save(dest, format="PNG")
        elif hasattr(target, "ndim") and hasattr(target, "dtype"):
            from PIL import Image
            import numpy as np

            arr = np.asarray(target)
            if arr.dtype != np.uint8:
                arr = np.clip(arr, 0, 255).astype(np.uint8)
            Image.fromarray(arr).save(dest, format="PNG")
        else:
            src = Path(str(target))
            dest = src if src.is_absolute() else (WORKSPACE / src)
        size = [0, 0]
        try:
            from PIL import Image

            with Image.open(dest) as _im:
                size = [int(_im.width), int(_im.height)]
        except Exception:
            pass
        return {
            "ok": dest.is_file(),
            "saved_path": str(dest),
            "size": size,
            "sent_to_chat": False,
            "hint": "Сохранено локально (НЕ отправлено в чат). Проверь через inspect_image(path, q) или отправь явно через send_photo(path, caption=...).",
        }

    def show(self, fig_or_path: Any = None, caption: str = "", filename: str = "", path: str = "") -> dict[str, Any]:
        """LOCAL-ONLY preview save (v5.1 Zero-Hidden-Auto-Send): saves image/figure to /workspace and NEVER posts to Telegram.
        To inspect locally use inspect_image(path, question). To deliver to Telegram call send_photo(path, caption=...) explicitly."""
        return self.save_image(fig_or_path, filename=filename or path)

    def ocr_boxes(
        self,
        img_or_path: Any,
        lang: str = "rus+eng",
        min_conf: int = 25,
        psm: int = 6,
        bg: str = "white",
    ) -> dict[str, Any]:
        """Run local Tesseract OCR on an image (PIL.Image, ndarray, or /workspace path) and return exact word bounding boxes.
        Properly composites transparent RGBA/WebP stickers onto white (or dark) background and upscales small images."""
        from PIL import Image
        import pytesseract

        if hasattr(img_or_path, "save") and callable(img_or_path.save):
            im = img_or_path
        elif hasattr(img_or_path, "ndim"):
            im = Image.fromarray(img_or_path)
        else:
            p = Path(str(img_or_path))
            if not p.is_absolute():
                p = WORKSPACE / p
            im = Image.open(p)
        orig_w, orig_h = im.size
        if im.mode in ("RGBA", "LA") or ("transparency" in getattr(im, "info", {})):
            rgba = im.convert("RGBA")
            fill_rgba = (20, 22, 28, 255) if str(bg).lower() == "dark" else (255, 255, 255, 255)
            canvas = Image.new("RGBA", rgba.size, fill_rgba)
            im = Image.alpha_composite(canvas, rgba).convert("RGB")
        elif im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        scale = 1
        if max(orig_w, orig_h) < 640:
            scale = 2
            im = im.resize((orig_w * scale, orig_h * scale), Image.Resampling.LANCZOS)
        cfg = f"--psm {int(psm)}"
        data = pytesseract.image_to_data(im, lang=str(lang), config=cfg, output_type=pytesseract.Output.DICT)
        words: list[dict[str, Any]] = []
        n = len(data.get("text") or [])
        for i in range(n):
            txt = str(data["text"][i] or "").strip()
            try:
                conf = float(data["conf"][i])
            except Exception:
                conf = -1.0
            if not txt or conf < float(min_conf):
                continue
            words.append({
                "text": txt,
                "x": int(round(int(data["left"][i]) / scale)),
                "y": int(round(int(data["top"][i]) / scale)),
                "w": int(round(int(data["width"][i]) / scale)),
                "h": int(round(int(data["height"][i]) / scale)),
                "conf": round(conf, 1),
                "line": (int(data["block_num"][i]), int(data["par_num"][i]), int(data["line_num"][i])),
            })
        full_text = " ".join(w["text"] for w in words)
        return {"ok": True, "size": [orig_w, orig_h], "word_count": len(words), "text": full_text, "words": words}

    def scan_images_ocr(
        self,
        paths_or_dir: Any,
        query: str = "",
        lang: str = "rus+eng",
        top_k: int = 12,
    ) -> list[dict[str, Any]]:
        """Batch-OCR a directory or list of image/sticker paths (handles transparent WebP/PNG with white+dark bg passes)
        and rank matches against `query` by normalized token & fuzzy overlap."""
        import re as _re
        from difflib import SequenceMatcher as _SM

        if isinstance(paths_or_dir, (str, Path)):
            p = Path(str(paths_or_dir))
            if not p.is_absolute():
                p = WORKSPACE / p
            if p.is_dir():
                exts = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
                files = sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in exts)
            else:
                files = [p] if p.is_file() else []
        else:
            files = []
            for item in (paths_or_dir or []):
                p = Path(str(item))
                if not p.is_absolute():
                    p = WORKSPACE / p
                if p.is_file():
                    files.append(p)

        def _norm(s: str) -> str:
            return _re.sub(r"[^a-zA-Zа-яА-ЯёЁ0-9]+", " ", (s or "").lower().replace("ё", "е")).strip()

        qnorm = _norm(query)
        qtoks = [t for t in qnorm.split() if len(t) >= 2]

        def _ocr_one(fp: Path) -> dict[str, Any]:
            try:
                r1 = self.ocr_boxes(str(fp), lang=lang, min_conf=15, psm=6, bg="white")
                txt = str(r1.get("text") or "").strip()
                if len(txt) < 6:
                    r2 = self.ocr_boxes(str(fp), lang=lang, min_conf=15, psm=6, bg="dark")
                    txt2 = str(r2.get("text") or "").strip()
                    if len(txt2) > len(txt):
                        txt = txt2
            except Exception:
                txt = ""
            hnorm = _norm(txt)
            score = 0.0
            if qnorm and hnorm:
                if qnorm in hnorm:
                    score = 1.0
                elif qtoks:
                    htoks = hnorm.split()
                    matched = 0.0
                    for qt in qtoks:
                        if qt in hnorm:
                            matched += 1.0
                        else:
                            best_f = max((_SM(None, qt, ht).ratio() for ht in htoks), default=0.0)
                            if best_f >= 0.72:
                                matched += best_f * 0.85
                    score = round(matched / float(len(qtoks)), 3)
            elif hnorm:
                score = 0.1
            return {"path": str(fp), "name": fp.name, "score": score, "ocr_text": txt[:400]}

        from concurrent.futures import ThreadPoolExecutor as _TPE
        with _TPE(max_workers=2) as pool:
            results = list(pool.map(_ocr_one, files[:150]))

        results.sort(key=lambda x: (-x["score"], -len(x["ocr_text"]), x["name"]))
        return results[: max(1, min(60, int(top_k)))]

    def draw_grid(self, img_or_path: Any, step: int = 50, out_path: str = "") -> str:
        """Draw a labeled pixel coordinate grid on a copy of an image for exact visual inspection (local-only)."""
        from PIL import Image, ImageDraw

        if hasattr(img_or_path, "save") and callable(img_or_path.save):
            im = img_or_path.convert("RGB").copy()
        else:
            p = Path(str(img_or_path))
            if not p.is_absolute():
                p = WORKSPACE / p
            im = Image.open(p).convert("RGB")
        draw = ImageDraw.Draw(im)
        st = max(20, int(step))
        w, h = im.size
        for x in range(0, w, st):
            draw.line([(x, 0), (x, h)], fill=(255, 0, 80), width=1)
            draw.rectangle([(x + 1, 1), (x + 34, 14)], fill=(255, 255, 255))
            draw.text((x + 2, 2), str(x), fill=(200, 0, 50))
        for y in range(0, h, st):
            draw.line([(0, y), (w, y)], fill=(0, 120, 255), width=1)
            draw.rectangle([(1, y + 1), (36, y + 14)], fill=(255, 255, 255))
            draw.text((2, y + 2), str(y), fill=(0, 80, 220))
        dest = Path(out_path) if out_path else (WORKSPACE / f"_grid_{uuid.uuid4().hex[:6]}.png")
        if not dest.is_absolute():
            dest = WORKSPACE / dest
        im.save(dest, format="PNG")
        return str(dest)

    def find_fonts(self, query: str = "", style: str = "", cyrillic: bool = True) -> list[dict[str, Any]]:
        """Discover installed .ttf/.otf fonts in the sandbox, optionally filtering by query, style (serif/sans/mono/bold), and Cyrillic support."""
        import glob as _glob
        from fontTools.ttLib import TTFont

        paths = sorted(set(
            _glob.glob("/usr/share/fonts/**/*.tt*", recursive=True)
            + _glob.glob("/usr/share/fonts/**/*.otf", recursive=True)
        ))
        ql = (query or "").strip().lower()
        sl = (style or "").strip().lower()
        out: list[dict[str, Any]] = []
        cyr_probe = [ord("А"), ord("я"), ord("Ж"), ord("щ")]
        for fp in paths:
            fn = Path(fp).name
            low = fp.lower()
            if ql and ql not in low:
                continue
            if sl and sl not in low:
                continue
            has_cyr = True
            if cyrillic:
                try:
                    if fp.lower().endswith(".ttc"):
                        tt = TTFont(fp, fontNumber=0, lazy=True)
                    else:
                        tt = TTFont(fp, lazy=True)
                    cmap = tt.getBestCmap() or {}
                    has_cyr = all(cp in cmap for cp in cyr_probe)
                    tt.close()
                except Exception:
                    has_cyr = False
                if not has_cyr:
                    continue
            out.append({"name": fn, "path": fp, "cyrillic": has_cyr})
        return out

    def inpaint_region(
        self,
        img_or_path: Any,
        boxes: list[tuple[int, int, int, int]],
        radius: int = 3,
        method: str = "telea",
        pad: int = 2,
        out_path: str = "",
    ) -> str:
        """Seamlessly remove text/objects inside (x, y, w, h) boxes using OpenCV cv2.inpaint, preserving background texture/gradient."""
        import cv2
        import numpy as np
        from PIL import Image

        if hasattr(img_or_path, "save") and callable(img_or_path.save):
            rgb = np.array(img_or_path.convert("RGB"))
        else:
            p = Path(str(img_or_path))
            if not p.is_absolute():
                p = WORKSPACE / p
            rgb = np.array(Image.open(p).convert("RGB"))
        h, w = rgb.shape[:2]
        mask = np.zeros((h, w), dtype=np.uint8)
        for box in boxes or []:
            bx, by, bw, bh = [int(v) for v in box]
            x1 = max(0, bx - int(pad))
            y1 = max(0, by - int(pad))
            x2 = min(w, bx + bw + int(pad))
            y2 = min(h, by + bh + int(pad))
            mask[y1:y2, x1:x2] = 255
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        flag = cv2.INPAINT_NS if str(method).lower() == "ns" else cv2.INPAINT_TELEA
        res_bgr = cv2.inpaint(bgr, mask, float(radius), flag)
        res_rgb = cv2.cvtColor(res_bgr, cv2.COLOR_BGR2RGB)
        dest = Path(out_path) if out_path else (WORKSPACE / f"_inpaint_{uuid.uuid4().hex[:6]}.png")
        if not dest.is_absolute():
            dest = WORKSPACE / dest
        Image.fromarray(res_rgb).save(dest, format="PNG")
        return str(dest)

    def compose_layers(
        self,
        layers: list[dict[str, Any]],
        out_path: str = "",
        canvas_size: Optional[tuple[int, int]] = None,
        bg_color: tuple[int, int, int, int] = (255, 255, 255, 255),
    ) -> dict[str, Any]:
        """Non-destructive multi-layer image composer (never modifies source files!).
        Each layer dict: {path, x=0, y=0, width=None, height=None, flip_h=False, flip_v=False,
        grayscale=False, remove_white_bg=False, white_thresh=240, opacity=1.0}."""
        from PIL import Image, ImageOps
        import numpy as np

        if not layers:
            raise ValueError("layers must be a non-empty list")
        opened: list[tuple[Any, dict[str, Any]]] = []
        max_w, max_h = 0, 0
        for spec in layers:
            p = Path(str(spec["path"]))
            if not p.is_absolute():
                p = WORKSPACE / p
            if not p.is_file():
                raise FileNotFoundError(f"Layer file not found: {p}")
            with Image.open(p) as raw_im:
                im = ImageOps.exif_transpose(raw_im).convert("RGBA")
            if spec.get("grayscale"):
                gray = ImageOps.grayscale(im.convert("RGB"))
                alpha = im.getchannel("A")
                im = Image.merge("RGBA", (gray, gray, gray, alpha))
            if spec.get("flip_h"):
                im = ImageOps.mirror(im)
            if spec.get("flip_v"):
                im = ImageOps.flip(im)
            if spec.get("remove_white_bg"):
                arr = np.array(im)
                thr = int(spec.get("white_thresh") or 240)
                mask = (arr[:, :, 0] >= thr) & (arr[:, :, 1] >= thr) & (arr[:, :, 2] >= thr)
                arr[mask, 3] = 0
                im = Image.fromarray(arr, mode="RGBA")
            w_req = spec.get("width")
            h_req = spec.get("height")
            if w_req or h_req:
                ow, oh = im.size
                nw = int(w_req) if w_req else max(1, int(round(ow * (int(h_req) / max(1, oh)))))
                nh = int(h_req) if h_req else max(1, int(round(oh * (int(w_req) / max(1, ow)))))
                im = im.resize((nw, nh), Image.Resampling.LANCZOS)
            op = float(spec.get("opacity", 1.0))
            if 0.0 <= op < 1.0:
                a = im.getchannel("A").point(lambda px: int(px * op))
                im.putalpha(a)
            x0, y0 = int(spec.get("x") or 0), int(spec.get("y") or 0)
            max_w = max(max_w, x0 + im.width)
            max_h = max(max_h, y0 + im.height)
            opened.append((im, spec))
        cw, ch = (int(canvas_size[0]), int(canvas_size[1])) if canvas_size else (max(1, max_w), max(1, max_h))
        canvas = Image.new("RGBA", (cw, ch), tuple(bg_color))
        for im, spec in opened:
            canvas.alpha_composite(im, (int(spec.get("x") or 0), int(spec.get("y") or 0)))
        dest = Path(out_path) if out_path else (WORKSPACE / f"comp_{uuid.uuid4().hex[:6]}.png")
        if not dest.is_absolute():
            dest = WORKSPACE / dest
        if dest.suffix.lower() in (".jpg", ".jpeg"):
            canvas.convert("RGB").save(dest, format="JPEG", quality=94)
        else:
            canvas.save(dest, format="PNG")
        metrics = self.visual_metrics(str(dest))
        return {"ok": True, "path": str(dest), "width": cw, "height": ch, "layers": len(opened), "metrics": metrics}

    def visual_metrics(self, path: str) -> dict[str, Any]:
        """Fast (<20ms) objective visual check of a generated/composited image (no VLM call!)."""
        from PIL import Image
        import numpy as np

        p = Path(path)
        if not p.is_absolute():
            p = WORKSPACE / p
        if not p.is_file():
            return {"ok": False, "error": f"File not found: {p}"}
        with Image.open(p) as raw_im:
            rgba = raw_im.convert("RGBA")
        arr = np.array(rgba)
        h, w = arr.shape[:2]
        alpha = arr[:, :, 3]
        alpha_cov = round(float((alpha > 10).mean() * 100.0), 2)
        non_white = (alpha > 10) & ((arr[:, :, 0] < 245) | (arr[:, :, 1] < 245) | (arr[:, :, 2] < 245))
        non_white_pct = round(float(non_white.mean() * 100.0), 2)
        ys, xs = np.where(non_white)
        if len(xs) > 0:
            bbox = [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())]
            clipped = [
                edge for edge, cond in (
                    ("left", bbox[0] == 0), ("top", bbox[1] == 0),
                    ("right", bbox[2] >= w - 1), ("bottom", bbox[3] >= h - 1),
                ) if cond
            ]
        else:
            bbox = []
            clipped = []
        return {
            "ok": True,
            "width": w,
            "height": h,
            "non_white_pct": non_white_pct,
            "alpha_coverage_pct": alpha_cov,
            "content_bbox": bbox,
            "clipped_edges": clipped,
        }

    def workspace_manifest(self) -> dict[str, Any]:
        """Compact inventory of /workspace separating downloaded originals vs generated outputs."""
        originals: list[dict[str, Any]] = []
        outputs: list[dict[str, Any]] = []
        if not WORKSPACE.is_dir():
            return {"originals": [], "outputs": []}
        for fp in sorted(WORKSPACE.iterdir(), key=lambda p: p.stat().st_mtime if p.is_file() else 0):
            if not fp.is_file() or fp.name.startswith("."):
                continue
            entry = {"name": fp.name, "size_kb": round(fp.stat().st_size / 1024.0, 1)}
            low = fp.name.lower()
            if low.startswith(("m", "dl_", "orig_", "src_", "ref_")) and not low.startswith("model"):
                originals.append(entry)
            else:
                outputs.append(entry)
        return {"originals": originals[:20], "outputs": outputs[:20]}

    def save_obj_mesh(
        self,
        vertices: list[tuple[float, float, float]],
        faces: list[tuple[int, ...]],
        out_path: str = "model.obj",
        name: str = "mesh",
    ) -> dict[str, Any]:
        """Write and verify a real 3D Wavefront .obj mesh (1-indexed faces auto-validated)."""
        if not vertices or not faces:
            raise ValueError("vertices and faces must both be non-empty")
        dest = Path(out_path)
        if not dest.is_absolute():
            dest = WORKSPACE / dest
        if dest.suffix.lower() != ".obj":
            dest = dest.with_suffix(".obj")
        n_v = len(vertices)
        lines = [f"# Slavik 3D OBJ ({name})", f"o {re.sub(r'[^A-Za-z0-9_]+', '_', name or 'mesh')}"]
        for v in vertices:
            lines.append(f"v {float(v[0]):.6f} {float(v[1]):.6f} {float(v[2]):.6f}")
        for f in faces:
            idxs = [int(i) for i in f]
            if len(idxs) < 3 or any(i < 1 or i > n_v for i in idxs):
                raise ValueError(f"Invalid 1-based face index in {idxs} (vertices={n_v})")
            lines.append("f " + " ".join(str(i) for i in idxs))
        dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return self.verify_mesh_obj(str(dest))

    def verify_mesh_obj(self, path: str) -> dict[str, Any]:
        """Verify an .obj 3D mesh file has valid vertices, valid face indices, and non-zero bounding box."""
        p = Path(path)
        if not p.is_absolute():
            p = WORKSPACE / p
        if not p.is_file():
            return {"ok": False, "error": f"File not found: {p}"}
        verts: list[tuple[float, float, float]] = []
        faces = 0
        bad_faces = 0
        for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw.strip()
            if s.startswith("v "):
                parts = s.split()[1:4]
                if len(parts) == 3:
                    verts.append((float(parts[0]), float(parts[1]), float(parts[2])))
            elif s.startswith("f "):
                toks = s.split()[1:]
                idxs = [int(t.split("/")[0]) for t in toks if t]
                if len(idxs) < 3 or any(i == 0 or abs(i) > len(verts) for i in idxs):
                    bad_faces += 1
                else:
                    faces += 1
        if not verts or not faces or bad_faces:
            return {"ok": False, "path": str(p), "vertices": len(verts), "faces": faces, "bad_faces": bad_faces}
        xs, ys, zs = [v[0] for v in verts], [v[1] for v in verts], [v[2] for v in verts]
        bbox = [round(max(xs) - min(xs), 4), round(max(ys) - min(ys), 4), round(max(zs) - min(zs), 4)]
        return {
            "ok": any(d > 0 for d in bbox),
            "artifact_kind": "3d_mesh_obj",
            "path": str(p),
            "vertices": len(verts),
            "faces": faces,
            "bbox_size": bbox,
            "size_bytes": p.stat().st_size,
        }

    def make_contact_sheet(
        self,
        paths: list[str],
        cols: int = 4,
        thumb_size: int = 280,
        out_path: str = "",
        start_index: int = 1,
    ) -> str:
        """Stitch up to 24 local images/stickers into a numbered [start..N] contact sheet for fast inspect_image() scanning.
        Properly composites transparent RGBA/WebP stickers onto a light neutral backdrop so both dark & outlined text are legible."""
        from PIL import Image, ImageDraw, ImageFont, ImageOps

        imgs: list[tuple[int, Any, str]] = []
        base_idx = max(1, int(start_index))
        for offset, raw_p in enumerate((paths or [])[:24]):
            p = Path(str(raw_p))
            if not p.is_absolute():
                p = WORKSPACE / p
            if not p.is_file():
                continue
            try:
                with Image.open(p) as raw_im:
                    if raw_im.mode in ("RGBA", "LA") or ("transparency" in getattr(raw_im, "info", {})):
                        rgba = raw_im.convert("RGBA")
                        bg = Image.new("RGBA", rgba.size, (235, 238, 244, 255))
                        im = Image.alpha_composite(bg, rgba).convert("RGB")
                    else:
                        im = raw_im.convert("RGB")
                    im = ImageOps.contain(im, (int(thumb_size), int(thumb_size)))
                imgs.append((base_idx + offset, im, str(p)))
            except Exception:
                continue
        if not imgs:
            raise ValueError("No readable images for contact sheet")
        c = max(1, min(int(cols), len(imgs)))
        r = (len(imgs) + c - 1) // c
        cell = int(thumb_size) + 28
        sheet = Image.new("RGB", (c * cell, r * cell), (34, 38, 46))
        draw = ImageDraw.Draw(sheet)
        badge_font = None
        for fp_f in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"):
            if Path(fp_f).is_file():
                badge_font = ImageFont.truetype(fp_f, 18)
                break
        tile_manifest: dict[str, str] = {}
        for pos, (num, im, src_str) in enumerate(imgs):
            tile_manifest[str(num)] = src_str
            cx0 = (pos % c) * cell + 4
            cy0 = (pos // c) * cell + 4
            cx1 = cx0 + cell - 8
            cy1 = cy0 + cell - 8
            draw.rectangle([(cx0, cy0), (cx1, cy1)], fill=(235, 238, 244), outline=(90, 100, 120), width=2)
            gx = (pos % c) * cell + (cell - im.width) // 2
            gy = (pos // c) * cell + (cell - im.height) // 2
            sheet.paste(im, (gx, gy))
            bx, by = cx0 + 4, cy0 + 4
            lbl = f"[{num}]"
            bw = max(46, 14 * len(lbl) + 12)
            draw.rectangle([(bx, by), (bx + bw, by + 26)], fill=(255, 215, 0), outline=(20, 20, 20), width=1)
            draw.text((bx + 6, by + 3), lbl, fill=(0, 0, 0), font=badge_font)
        dest = Path(out_path) if out_path else (WORKSPACE / f"_sheet_{uuid.uuid4().hex[:6]}.png")
        if not dest.is_absolute():
            dest = WORKSPACE / dest
        sheet.save(dest, format="PNG")
        try:
            Path(str(dest) + ".manifest.json").write_text(
                json.dumps({"sheet_path": str(dest), "tiles": tile_manifest}, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        except Exception:
            pass
        return str(dest)

    def list_chat_sticker_packs(self, query: str = "", limit: int = 40, scan_messages: int = 600) -> list[dict[str, Any]]:
        """List sticker packs used in THIS chat (linked group pack, full-history addstickers links, query-near packs & recent)."""
        return _rpc_call("list_chat_sticker_packs", query=str(query), limit=int(limit), scan_messages=int(scan_messages))

    def download_sticker_pack(self, short_name: str, limit: int = 200, out_dir: str = "") -> dict[str, Any]:
        """Download ALL stickers (up to 200 full pack, cached!) from a Telegram sticker pack into /workspace/<out_dir>."""
        return _rpc_call("download_sticker_pack", short_name=str(short_name), limit=int(limit), out_dir=str(out_dir))

    def list_artifacts(self, key: str = "", limit: int = 15) -> list[dict[str, Any]]:
        """List previously created & sent sandbox artifacts (charts, edited images, PDFs, HTML cards, videos) for this chat."""
        return _rpc_call("list_artifacts", key=str(key), limit=int(limit))

    def load_artifact_code(self, key_or_id: Any) -> dict[str, Any]:
        """Load the exact saved recipe_code and metadata of a prior artifact version for surgical revisions."""
        return _rpc_call("load_artifact_code", key_or_id=str(key_or_id))

    def env_info(self) -> dict[str, Any]:
        """Inspect installed Python libraries, CLI tools, Cyrillic fonts, and workspace files in one call."""
        import importlib.util
        import shutil

        pkgs = [
            "PIL", "numpy", "cv2", "scipy", "skimage", "pytesseract", "matplotlib",
            "seaborn", "pandas", "sympy", "imageio", "qrcode", "fitz", "cairosvg",
            "reportlab", "weasyprint", "pydub", "soundfile", "openpyxl", "docx",
            "xlsxwriter", "lxml", "bs4", "fontTools",
        ]
        bins = ["ffmpeg", "ffprobe", "tesseract", "convert", "magick", "pdftoppm", "rsvg-convert", "gifsicle", "optipng", "pngquant", "fc-list"]
        fonts = self.find_fonts(cyrillic=True)
        return {
            "python_packages": [p for p in pkgs if importlib.util.find_spec(p)],
            "cli_tools": [b for b in bins if shutil.which(b)],
            "cyrillic_fonts_count": len(fonts),
            "sample_cyrillic_fonts": [f["name"] for f in fonts[:24]],
            "workspace_files": _workspace_listing(is_owner=_CURRENT_IS_OWNER)[:30],
            "limits": {"ram_mb": 1024, "cpus": 2, "network": "offline (use RPC web_*/fetch_file for web)", "max_rpc_per_exec": 80},
        }

    def make_sticker_webp(
        self,
        src_path: str,
        out_path: str = "/workspace/sticker.webp",
        caption: str = "",
        circle: bool = True,
        outline: bool = True,
        remove_bg: bool = False,
    ) -> str:
        """Build a 512x512 RGBA Telegram sticker WebP from any image/avatar.
        Set remove_bg=True (with circle=False) to cleanly cut out solid white/chroma backgrounds via border floodfill."""
        from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

        src = Path(str(src_path))
        if not src.is_absolute():
            src = WORKSPACE / src
        dst = Path(str(out_path or "/workspace/sticker.webp"))
        if not dst.is_absolute():
            dst = WORKSPACE / dst
        if dst.suffix.lower() != ".webp":
            dst = dst.with_suffix(".webp")

        with Image.open(src) as raw_im:
            im = ImageOps.exif_transpose(raw_im).convert("RGBA")

        if remove_bg and im.getchannel("A").getextrema()[0] >= 200:
            if max(im.size) > 768:
                im.thumbnail((768, 768), Image.Resampling.LANCZOS)
            w0, h0 = im.size
            work = im.copy()
            for sx, sy in ((0, 0), (w0 - 1, 0), (0, h0 - 1), (w0 - 1, h0 - 1), (w0 // 2, 0), (w0 // 2, h0 - 1)):
                if work.getpixel((sx, sy))[3] > 0:
                    try:
                        ImageDraw.floodfill(work, (sx, sy), (0, 0, 0, 0), thresh=38)
                    except Exception:
                        pass
            wa = work.getchannel("A")
            opaque_ratio = sum(wa.histogram()[128:]) / float(max(1, w0 * h0))
            if 0.08 <= opaque_ratio <= 0.94:
                work.putalpha(wa.filter(ImageFilter.GaussianBlur(0.8)))
                bbox = work.getchannel("A").point(lambda v: 255 if v > 24 else 0).getbbox()
                im = work.crop(bbox) if bbox else work
                circle = False

        canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        pad = 24 if outline else 8
        bottom_pad = 72 if caption.strip() else pad
        box_w = 512 - 2 * pad
        box_h = 512 - pad - bottom_pad
        side = min(box_w, box_h)

        if circle:
            cropped = ImageOps.fit(im, (side, side), method=Image.Resampling.LANCZOS)
            mask = Image.new("L", (side, side), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, side - 1, side - 1), fill=255)
            fg = Image.new("RGBA", (side, side), (0, 0, 0, 0))
            fg.paste(cropped, (0, 0), mask)
            ox = (512 - side) // 2
            oy = pad + max(0, (box_h - side) // 2)
        else:
            fg = im.copy()
            sc_fg = min(box_w / float(max(1, fg.width)), box_h / float(max(1, fg.height)))
            nw_fg = max(1, min(box_w, int(round(fg.width * sc_fg))))
            nh_fg = max(1, min(box_h, int(round(fg.height * sc_fg))))
            if (nw_fg, nh_fg) != fg.size:
                fg = fg.resize((nw_fg, nh_fg), Image.Resampling.LANCZOS)
            ox = (512 - fg.width) // 2
            oy = pad + max(0, (box_h - fg.height) // 2)

        fg_canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        fg_canvas.alpha_composite(fg, (ox, oy))
        if outline:
            alpha = fg_canvas.getchannel("A")
            expanded = alpha.filter(ImageFilter.MaxFilter(15)).filter(ImageFilter.GaussianBlur(0.8))
            border_layer = Image.new("RGBA", (512, 512), (255, 255, 255, 255))
            border_layer.putalpha(expanded)
            canvas.alpha_composite(border_layer, (0, 0))
        canvas.alpha_composite(fg_canvas, (0, 0))

        cap = (caption or "").strip()
        if cap:
            draw = ImageDraw.Draw(canvas)
            font_path = "/usr/local/lib/python3.12/site-packages/matplotlib/mpl-data/fonts/ttf/DejaVuSans-Bold.ttf"
            fsize = 42
            font = ImageFont.truetype(font_path, fsize) if Path(font_path).is_file() else ImageFont.load_default()
            while fsize > 18 and Path(font_path).is_file():
                font = ImageFont.truetype(font_path, fsize)
                bb = draw.textbbox((0, 0), cap, font=font, stroke_width=4)
                if (bb[2] - bb[0]) <= 480:
                    break
                fsize -= 3
            bb = draw.textbbox((0, 0), cap, font=font, stroke_width=4)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            tx = max(8, (512 - tw) // 2)
            ty = min(504 - th, 512 - th - 14)
            draw.text((tx, ty), cap, font=font, fill=(255, 255, 255, 255), stroke_width=4, stroke_fill=(15, 18, 26, 255))

        canvas.save(dst, format="WEBP", quality=92, method=4)
        return str(dst)

    def video_to_gif(
        self,
        src_path: str,
        out_path: str = "/workspace/meme.gif",
        start_sec: float = 0.0,
        duration_sec: float = 4.0,
        fps: int = 12,
        width: int = 420,
        top_text: str = "",
        bottom_text: str = "",
    ) -> str:
        """Convert/trim a video or GIF in /workspace into an optimized GIF meme using ffmpeg + optional Pillow captions."""
        import subprocess
        from PIL import Image, ImageDraw, ImageFont, ImageSequence

        src = Path(str(src_path))
        if not src.is_absolute():
            src = WORKSPACE / src
        if not src.is_file():
            raise FileNotFoundError(f"Файл не найден: {src}")
        dst = Path(str(out_path or "/workspace/meme.gif"))
        if not dst.is_absolute():
            dst = WORKSPACE / dst
        if dst.suffix.lower() != ".gif":
            dst = dst.with_suffix(".gif")

        dur = max(0.5, min(12.0, float(duration_sec or 4.0)))
        fps_c = max(6, min(20, int(fps or 12)))
        w_c = max(160, min(640, int(width or 420)))
        ss = max(0.0, float(start_sec or 0.0))

        raw_gif = WORKSPACE / f".tmp_gif_{uuid.uuid4().hex[:6]}.gif"
        vf = f"fps={fps_c},scale={w_c}:-1:flags=lanczos,split[s0][s1];[s0]palettegen=max_colors=128[p];[s1][p]paletteuse=dither=bayer"
        cmd = ["ffmpeg", "-y", "-ss", f"{ss:.2f}", "-t", f"{dur:.2f}", "-i", str(src), "-vf", vf, str(raw_gif)]
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=35, check=False)
        if proc.returncode != 0 or not raw_gif.is_file():
            raise RuntimeError(f"ffmpeg failed: {proc.stderr.decode('utf-8', errors='ignore')[-300:]}")

        top_t = (top_text or "").strip()
        bot_t = (bottom_text or "").strip()
        if not top_t and not bot_t:
            raw_gif.replace(dst)
            return str(dst)

        font_path = "/usr/local/lib/python3.12/site-packages/matplotlib/mpl-data/fonts/ttf/DejaVuSans-Bold.ttf"
        frames = []
        durations = []
        with Image.open(raw_gif) as im:
            for fr in ImageSequence.Iterator(im):
                rgb = fr.convert("RGBA")
                draw = ImageDraw.Draw(rgb)
                W, H = rgb.size
                fsize = max(16, min(32, W // 14))
                font = ImageFont.truetype(font_path, fsize) if Path(font_path).is_file() else ImageFont.load_default()
                max_tw = int(W * 0.90)

                def _wrap_gif_txt(raw_t: str) -> list[str]:
                    words = raw_t.split()
                    if not words:
                        return []
                    lns, cur = [], words[0]
                    for w in words[1:]:
                        bb0 = draw.textbbox((0, 0), f"{cur} {w}", font=font, stroke_width=3)
                        if (bb0[2] - bb0[0]) <= max_tw:
                            cur = f"{cur} {w}"
                        else:
                            lns.append(cur)
                            cur = w
                    lns.append(cur)
                    return lns[:3]

                for txt, is_top in ((top_t, True), (bot_t, False)):
                    if not txt:
                        continue
                    lns = _wrap_gif_txt(txt)
                    metrics = [(ln, *(draw.textbbox((0, 0), ln, font=font, stroke_width=3)[2:])) for ln in lns]
                    tot_h = sum(h_i for _, _, h_i in metrics) + max(0, len(metrics) - 1) * 4
                    cy = 10 if is_top else max(10, H - tot_h - 14)
                    for ln, lw, lh in metrics:
                        tx = max(6, (W - lw) // 2)
                        draw.text((tx, cy), ln, font=font, fill=(255, 255, 255, 255), stroke_width=3, stroke_fill=(0, 0, 0, 255))
                        cy += lh + 4
                frames.append(rgb.convert("P", palette=Image.Palette.ADAPTIVE, colors=128))
                durations.append(int(fr.info.get("duration") or int(1000 / fps_c)))
        try:
            raw_gif.unlink()
        except OSError:
            pass
        if not frames:
            raise RuntimeError("Не удалось собрать кадры GIF")
        frames[0].save(dst, save_all=True, append_images=frames[1:], duration=durations, loop=0, optimize=True)
        return str(dst)

    def video_to_webm_sticker(
        self,
        src_path: str,
        out_path: str = "/workspace/sticker.webm",
        start_sec: float = 0.0,
        duration_sec: float = 2.9,
        fps: int = 20,
    ) -> str:
        """Convert/trim a video in /workspace into a Telegram WEBM VP9 video sticker (<=512px, <=2.95s, <=256KB, no audio)."""
        import subprocess

        src = Path(str(src_path))
        if not src.is_absolute():
            src = WORKSPACE / src
        if not src.is_file():
            raise FileNotFoundError(f"Файл не найден: {src}")
        dst = Path(str(out_path or "/workspace/sticker.webm"))
        if not dst.is_absolute():
            dst = WORKSPACE / dst
        if dst.suffix.lower() != ".webm":
            dst = dst.with_suffix(".webm")

        dur = max(0.4, min(2.95, float(duration_sec or 2.9)))
        ss = max(0.0, float(start_sec or 0.0))
        vf_base = "scale='if(gte(iw,ih),512,-2)':'if(gte(iw,ih),-2,512)':flags=lanczos"
        last_err = ""
        for fps_c, crf_c in ((max(12, min(28, int(fps or 20))), 36), (18, 44), (14, 52)):
            cmd = [
                "ffmpeg", "-y", "-ss", f"{ss:.2f}", "-t", f"{dur:.2f}", "-i", str(src),
                "-vf", f"fps={fps_c},{vf_base}", "-an", "-c:v", "libvpx-vp9", "-pix_fmt", "yuv420p",
                "-crf", str(crf_c), "-b:v", "0", "-deadline", "good", "-cpu-used", "4", str(dst),
            ]
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=40, check=False)
            if proc.returncode == 0 and dst.is_file() and dst.stat().st_size <= 256 * 1024:
                return str(dst)
            last_err = proc.stderr.decode("utf-8", errors="ignore")[-260:]
        raise RuntimeError(f"ffmpeg video_to_webm_sticker failed or >256KB: {last_err}")

    def list_skills(self) -> list[dict[str, str]]:
        """List available skill playbooks in /skills with one-line summaries."""
        if not SKILLS_DIR.is_dir():
            return []
        out: list[dict[str, str]] = []
        for fp in sorted(SKILLS_DIR.glob("*.md")):
            try:
                first = fp.read_text(encoding="utf-8").splitlines()[0].lstrip("# ").strip()
            except Exception:
                first = fp.stem
            out.append({"name": fp.stem, "title": first})
        return out

    def read_skill(
        self,
        name: Any = "",
        *,
        names: Optional[list[str]] = None,
        include_api_help: Optional[list[str]] = None,
    ) -> str:
        """Read one or more skill playbooks from /skills (supports `name='...'`, `names=[...]`, and `include_api_help=[...]`)."""
        if not SKILLS_DIR.is_dir():
            return "Папка /skills не смонтирована."
        req_names: list[str] = []
        if isinstance(name, (list, tuple, set)):
            for n_item in name:
                ns = str(n_item or "").strip()
                if ns and ns not in req_names:
                    req_names.append(ns)
        elif name and str(name).strip():
            req_names.append(str(name).strip())
        for n_item in (names or ()):
            ns = str(n_item or "").strip()
            if ns and ns not in req_names:
                req_names.append(ns)
        help_topics = [str(t or "").strip() for t in (include_api_help or ()) if str(t or "").strip()]

        if not req_names and not help_topics:
            return "\n".join(f"- {s['name']}: {s['title']}" for s in self.list_skills())

        sections: list[str] = []
        all_fps = sorted(SKILLS_DIR.glob("*.md"))
        avail = ", ".join(s["name"] for s in self.list_skills())
        for raw_q in req_names[:5]:
            q = raw_q.strip().lower().removesuffix(".md")
            exact = SKILLS_DIR / f"{q}.md"
            if exact.is_file():
                txt = exact.read_text(encoding="utf-8")
                sections.append(txt if len(req_names) == 1 and not help_topics else f"═══ SKILL: {exact.stem} ═══\n{txt}")
                continue
            found_txt: Optional[tuple[str, str]] = None
            for fp in all_fps:
                txt = fp.read_text(encoding="utf-8")
                if q in fp.stem.lower() or q in txt[:260].lower():
                    found_txt = (fp.stem, txt)
                    break
            if found_txt is not None:
                sections.append(
                    found_txt[1]
                    if len(req_names) == 1 and not help_topics
                    else f"═══ SKILL: {found_txt[0]} ═══\n{found_txt[1]}"
                )
            else:
                sections.append(f"Скилл '{raw_q}' не найден. Доступны: {avail}")
        for h_topic in help_topics[:5]:
            sections.append(f"═══ SANDBOX API: {h_topic} ═══\n{self.help_api(h_topic)}")
        return "\n\n".join(sections)

    # Video & Audio Studio SDK methods live in SandboxVideoHelpersMixin (sandbox_video_helpers.py).

    def help_api(self, topic: str = "") -> str:
        """Inspect available sandbox helpers. Pass a function name or keyword (e.g. help_api('ocr_boxes') or help_api('audio_stats')) for exact signature & docstring."""
        import inspect as _inspect

        eff_avail = _CURRENT_SDK_AVAILABILITY
        eff_scope = (_CURRENT_SCOPE_MODE or "interactive").strip().lower()
        q = str(topic or "").strip().lower()
        if q:
            matches: list[str] = []
            for name in sorted(dir(self)):
                if name.startswith("_"):
                    continue
                spec = _cap_reg.resolve_capability(name)
                if spec is not None and ("python" not in spec.transports or not _cap_reg.is_capability_available(spec, eff_avail)):
                    continue
                fn = getattr(self, name, None)
                if not callable(fn):
                    continue
                doc = (_inspect.getdoc(fn) or "").strip()
                if q == name.lower() or q in name.lower() or q in doc.lower():
                    if spec is not None and spec.signature:
                        sig_line = spec.signature
                        if spec.returns:
                            sig_line += " -> {" + ", ".join(spec.returns) + "}"
                    else:
                        try:
                            sig_line = f"{name}{_inspect.signature(fn)}"
                        except Exception:
                            sig_line = f"{name}(...)"
                    matches.append(f"{sig_line}\n  {doc}")
            if matches:
                return "\n\n".join(matches[:12])
            return f"Метод '{topic}' не найден. Вызови help_api() для общего списка или env_info() для списка библиотек/шрифтов."

        sdk_catalog = _cap_reg.render_python_sdk_catalog(
            availability=eff_avail,
            scope=eff_scope,
            detail="full",
        )
        ta_ok = bool(eff_avail.get("toster_archive", False)) if eff_avail is not None else False
        art_ok = bool(eff_avail.get("allow_art", True)) if eff_avail is not None else True
        voice_ok = bool(eff_avail.get("allow_voice", True)) if eff_avail is not None else True
        stickers_ok = bool(eff_avail.get("allow_stickers", True)) if eff_avail is not None else True

        methods = [
            sdk_catalog,
            "=== ПРАВИЛО ЧИСТОГО ХАРНЕСА: НИЧТО не отправляется в чат само! ===",
            "save_image(fig_or_img, filename='') / show(...) — ТОЛЬКО локальное сохранение в /workspace (НЕ шлёт в Telegram!).",
            "stage_media(source, filename='') — подготовка входного медиа из сообщения чата ({'kind':'message','msg_id':...} / '#9259'), сейфа ({'kind':'vault','media_id':...} / 'vault:ID') или аватара ({'kind':'avatar','user':...,'index':0} / 'A-1') в /workspace с sha256, mime, source и probe.",
            "audio_stats(paths, pitch=False) — физические метрики аудио (decoded, duration_sec, sample_rate, channels, rms_dbfs, peak_dbfs, clipped_samples, silence.ratio при -55 dBFS, и YIN pitch.median_hz / voiced_fraction при pitch=True).",
            "check_project(path, commands=[['python','-m','pytest','-q']]) проверяет дерево или ZIP, синтаксис Python, импорты и запускает заданные проверки в песочнице. По умолчанию без запуска.",
            "package_files(paths, output='') -> пакует файлы/папки в проверенный ZIP в корне /workspace (sha256, archive_verified) · inspect_artifact(path) -> факты по ZIP/картинке/видео/PDF/HTML/SVG/коду · look(path, crop=None, label='', pin=False) / observe → img#N · render_preview(path, output='', viewport=None, pages=None, full_page=False, observe=False, actions=None, wait_ms=None) -> PNG-превью для SVG/PDF/HTML/видео/GIF.",
            "=== Компьютерное зрение, OCR, шрифты и локальные утилиты ===",
            "ocr_boxes(img_or_path, lang='rus+eng', min_conf=25) · inpaint_region(img_or_path, boxes=[(x,y,w,h)]) · find_fonts(query='', style='', cyrillic=True) · draw_grid(img_or_path, step=50) · make_contact_sheet(paths, cols=3) · clean_plot_label(name, max_len=32) · env_info()",
            "inspect_image(path_or_msg_id, question=...) / vision(...) · ocr_vlm(target, hint='') · inspect_pdf(target, question='')",
            "=== Чат, история, веб и аналитика (только CHAT_ID) ===",
            "compare_records(rows, entity=..., feature=...) · chat_sql(sql, params=None, limit=200) · live_quote(symbols=['USD/KZT','BTC/USD'], history_days=7)",
            "chat_topics() / chat_oldest() / chat_recent(limit=100) / chat_history_by_date(...) / chat_search(...) / chat_context(msg_id) / chat_semantic_search(...) / hybrid_search(...)",
            "web_search(query, ...) / web_extract(urls, ...) / web_crawl(url, ...) / web_map(url, ...) / web_image_search(query) / pinterest_search(query) / pinterest_board(board_or_url) / fetch_url(url) / fetch_file(url, filename='', referer='') / download_gallery(url, max_items=10)",
            "=== Видео и аудио локальный монтаж (read_skill('video_studio')) ===",
            "probe_media(path) / audio_stats(paths, pitch=False) / verify_deliverable(paths, pitch=False, observe=False) / preflight_verify_media(path) / ffmpeg_run(args) / extract_frames(video_path, ...) / trim_media / ken_burns_clip / concat_videos / stack_videos / overlay_caption / burn_subtitles / mix_or_replace_audio / make_video_sticker / convert_media",
            "detect_beats(audio_path) / make_edit_clip(...) / build_beat_edit(...) / build_sentence_mashup(...) / kimo_status() / kimo_tools(query='') / kimo_describe(name) / kimo_call(tool, observe=False, **args)",
        ]
        if voice_ok:
            methods.append("tts_to_file(text, filename='', voice_id='') / tts_to_files(items, concurrency=3, workspace_only=False) / search_voices(query='', language='ru', limit=8) / build_multivoice_track(lines, dst) / build_audio_pack(items=None, out_dir='/workspace/audio_pack', base_audio='', notes=None, format='mp3') / dub_video(src_video, lines, dst)")
        if art_ok:
            methods.append("generate_art_to_file(prompt, filename='', refs=None, ...) / generate_arts_to_files(items, concurrency=3)")
        if ta_ok:
            methods.append("toster_archive_query(action='search'|'find'|'words'|'sql'|'read'|'videos'|'games'|'compare'|'schema', ...) / fetch_archive_words(text='', speaker='', lines=[...], fresh=False)")
        if stickers_ok:
            methods.append("make_sticker_webp(src_path, ...) / video_to_webm_sticker(src_path, ...) / send_sticker(doc_id) / send_sticker_file(path)")
        methods.extend([
            "=== Серии 1..N и параллельные RPC ===",
            "api.batch_create(items, title='', plan_id='') → batch_id; api.batch_record(batch_id, item_id, status, output_refs=None, metrics=None, error_code=None); api.batch_record_many(batch_id, records); api.batch_status(batch_id).",
            "api.batch([api.defer.web_search(query='...'), api.defer.chat_search(query='...')], max_concurrency=6) — параллельное выполнение read-only RPC с гарантией len(results) == len(calls).",
            "Лимиты: 1024 МБ RAM, 2 CPU, 250 МБ /workspace, до 80 RPC/запуск, до 4 отправок медиа за ход. Ищи файлы внутри /workspace и /skills, без glob('/**', recursive=True).",
        ])
        return "Available sandbox capabilities:\n- " + "\n- ".join(methods)


def _workspace_listing(is_owner: bool = False) -> list[str]:
    out: list[str] = []
    try:
        out.extend(sorted(p.name for p in WORKSPACE.iterdir() if not p.name.startswith("."))[:35])
    except Exception:
        pass
    if is_owner:
        chat_ws = Path("/chat_workspace")
        try:
            if chat_ws.is_dir():
                for p in sorted(chat_ws.iterdir(), key=lambda x: x.name):
                    if not p.name.startswith("."):
                        out.append(f"/chat_workspace/{p.name}")
                        if len(out) >= 45:
                            break
        except Exception:
            pass
    return out



def main() -> None:
    global PROTO_IN, PROTO_OUT
    if PROTO_IN is None or PROTO_OUT is None:
        PROTO_IN, PROTO_OUT = _setup_protocol_channel()
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    os.umask(0o000)
    os.chdir(WORKSPACE)
    install_font_fallback()

    from IPython.core.interactiveshell import InteractiveShell

    shell = InteractiveShell()
    try:
        shell.colors = "NoColor"
    except Exception:
        pass

    err_holder: dict[str, Any] = {"buf": None}

    def _capture_tb(etype, evalue, stb):  # IPython renders a concise, user-code-focused traceback
        buf = err_holder.get("buf")
        if buf is not None:
            try:
                buf.write(shell.InteractiveTB.stb2text(stb) + "\n")
            except Exception:
                buf.write("".join(traceback.format_exception_only(etype, evalue)))

    shell._showtraceback = _capture_tb  # type: ignore[assignment]

    api = SlavikSandboxAPI()
    tavily_client = TavilySandboxClient(api)
    ns: dict[str, Any] = {
        "api": api,
        "bot": api,
        "tavily": tavily_client,
        "WORKSPACE": str(WORKSPACE),
        "SKILLS_DIR": str(SKILLS_DIR),
        "FONT_BOLD": "/usr/local/lib/python3.12/site-packages/matplotlib/mpl-data/fonts/ttf/DejaVuSans-Bold.ttf",
        "FONT_REGULAR": "/usr/local/lib/python3.12/site-packages/matplotlib/mpl-data/fonts/ttf/DejaVuSans.ttf",
        "Path": Path,
        "json": json,
        "os": os,
    }
    # Bind every SDK method directly as a top-level function for effortless Unharnessed coding
    for name in dir(api):
        if not name.startswith("_"):
            ns[name] = getattr(api, name)
    shell.push(ns)

    # Guard against accidental "import read_skill" / "import clean_plot_label" ModuleNotFoundError
    import types as _types
    class _CallableHelperMod(_types.ModuleType):
        def __init__(self, mod_name: str, fn: Any):
            super().__init__(mod_name)
            self._fn = fn
        def __call__(self, *a: Any, **kw: Any) -> Any:
            return self._fn(*a, **kw)
    for _hname in ("read_skill", "list_skills", "clean_plot_label", "chat_recent", "count_mentions"):
        if _hname in ns and _hname not in sys.modules:
            sys.modules[_hname] = _CallableHelperMod(_hname, ns[_hname])

    # Protected built-in SDK helpers restored before each exec so user code in an earlier turn cannot corrupt them!
    protected_sdk = {
        k: ns[k]
        for k in (
            "clean_plot_label", "read_skill", "list_skills", "chat_recent", "chat_history_by_date",
            "chat_sql", "compare_records", "live_quote",
            "chat_search", "count_mentions", "check_my_quota", "show", "save_image", "send_photo",
            "check_project", "package_files", "inspect_artifact", "render_preview", "look", "observe", "send_file", "send_video", "send_album", "fetch_file", "download_file", "download_gallery", "stage_media", "list_project_artifacts", "check_chat_duplicates", "download_media", "search_music", "download_audio", "detect_beats",
            "make_edit_clip", "build_beat_edit", "build_sentence_mashup", "fetch_archive_words", "fetch_synced_lyrics", "trim_to_words",
            "mark_bad_archive_clip", "verify_mashup_speakers", "load_mashup_clips",
            "build_song_mashup", "verify_mashup", "search_voices", "build_multivoice_track", "build_audio_pack", "dub_video",
            "kimo_status", "kimo_tools", "kimo_describe", "kimo_call", "kimo_reset",
            "inspect_video", "youtube_find_windows",
            "generate_art_to_file", "generate_arts_to_files", "tts_to_file", "tts_to_files", "toster_archive_query", "probe_media", "audio_stats", "verify_deliverable",
            "preflight_verify_media", "ffmpeg_run", "extract_frames", "trim_media", "ken_burns_clip",
            "concat_videos", "stack_videos", "overlay_caption", "burn_subtitles", "mix_or_replace_audio",
            "make_video_sticker", "convert_media",
            "inspect_image", "vision", "ocr_vlm", "inspect_pdf", "click_bot_button", "help_api", "env_info", "ocr_boxes", "scan_images_ocr",
            "draw_grid", "find_fonts", "inpaint_region", "compose_layers", "visual_metrics", "workspace_manifest",
            "save_obj_mesh", "verify_mesh_obj",
            "make_contact_sheet", "make_ref_board", "list_avatars", "download_avatar", "download_avatars", "list_chat_sticker_packs",
            "download_sticker_pack", "list_artifacts", "load_artifact_code",
            "send_dice", "edit_my_message", "media_index", "media_status", "media_find", "media_clip", "video_to_meme",
            "batch_create", "batch_record", "batch_record_many", "batch_status",
            "call", "batch", "dossier", "reverse_image_search", "identify_audio", "video_search", "chat_analytics", "style_consult",
        )
        if k in ns
    }
    reserved = set(ns) | {
        "In", "Out", "get_ipython", "exit", "quit", "open",
        "CHAT_ID", "CHAT_TITLE", "SENDER_ID", "SENDER_NAME", "SENDER_USERNAME", "MSG_ID",
    }

    _send({"type": "ready"})

    # v9.6 Speed Engine: warm-import heavy analytical/visual libs in background daemon thread while idle!
    def _bg_preimport() -> None:
        try:
            import numpy  # noqa: F401
            import PIL.Image  # noqa: F401
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot  # noqa: F401
            SlavikSandboxAPI._get_dejavu_cmap()
            import pandas  # noqa: F401
        except Exception:
            pass

    threading.Thread(target=_bg_preimport, name="sandbox_preimport", daemon=True).start()

    while True:
        line = PROTO_IN.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        if req.get("type") == "ping":
            _send({"type": "pong"})
            continue
        if req.get("type") != "exec":
            continue

        global _CURRENT_IS_OWNER, _CURRENT_SDK_AVAILABILITY, _CURRENT_SCOPE_MODE, _ACTIVE_EXEC_THREAD_ID
        exec_id = str(req.get("id", "0"))
        code = str(req.get("code", ""))
        ctx = req.get("context") or {}
        _CURRENT_IS_OWNER = bool(ctx.get("is_owner", False))
        raw_avail = ctx.get("sdk_availability")
        _CURRENT_SDK_AVAILABILITY = {str(k): bool(v) for k, v in raw_avail.items()} if isinstance(raw_avail, dict) else None
        _CURRENT_SCOPE_MODE = "project" if str(ctx.get("scope_mode") or "").strip().lower() == "project" else "interactive"
        with _EXEC_STATE_LOCK:
            _ACTIVE_EXEC_TOKENS.add(exec_id)
            _ACTIVE_EXEC_THREAD_ID = threading.get_ident()
        _tok_reset = _EXEC_TOKEN_VAR.set(exec_id)
        shell.push(
            {
                **protected_sdk,
                "context": {"preferences": ctx.get("preferences", [])},
                "CHAT_ID": ctx.get("chat_id"),
                "CHAT_TITLE": ctx.get("chat_title", ""),
                "SENDER_ID": ctx.get("sender_id"),
                "SENDER_NAME": ctx.get("sender_name", ""),
                "SENDER_USERNAME": ctx.get("sender_username", ""),
                "MSG_ID": ctx.get("msg_id"),
            }
        )

        _img_exts = {".png", ".jpg", ".jpeg", ".webp"}
        def _img_mtimes() -> dict[str, int]:
            out_m: dict[str, int] = {}
            try:
                for p in WORKSPACE.iterdir():
                    if p.is_file() and p.suffix.lower() in _img_exts:
                        out_m[p.name] = p.stat().st_mtime_ns
            except Exception:
                pass
            return out_m
        _imgs_before = _img_mtimes()

        out_buf = CappedIO(STDOUT_CAP)
        err_buf = CappedIO(STDERR_CAP)
        err_holder["buf"] = err_buf
        ok = True
        result_repr = ""
        saved = (sys.stdout, sys.stderr)
        try:
            sys.stdout, sys.stderr = out_buf, err_buf
            res = shell.run_cell(code, store_history=True)
            if res.error_before_exec is not None or res.error_in_exec is not None:
                ok = False
                if not err_buf.getvalue().strip():
                    exc = res.error_before_exec or res.error_in_exec
                    err_buf.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
            elif res.result is not None:
                try:
                    result_repr = repr(res.result)[:3000]
                except Exception as e:
                    result_repr = f"<repr failed: {e!r}>"
        except BaseException:  # noqa: BLE001 — SystemExit/KeyboardInterrupt from user code must not kill the REPL
            ok = False
            err_buf.write(traceback.format_exc()[-STDERR_CAP:])
        finally:
            with _EXEC_STATE_LOCK:
                _ACTIVE_EXEC_TOKENS.discard(exec_id)
                _ACTIVE_EXEC_THREAD_ID = 0
            _EXEC_TOKEN_VAR.reset(_tok_reset)
            _terminate_child_processes()
            sys.stdout, sys.stderr = saved
            err_holder["buf"] = None

        if ok and len(code.strip()) >= 40:
            _imgs_after = _img_mtimes()
            _changed_imgs = sorted(n for n, mt in _imgs_after.items() if _imgs_before.get(n) != mt)
            _code_low = code.lower()
            if _changed_imgs and any(
                tok in _code_low
                for tok in ("savefig", "plt.", "matplotlib", "subplots", "ax.", "axes", "pie(", "bar(", "barh(", "plot(", "show(", "imagedraw", "pil")
            ):
                try:
                    _hdr = f"# Auto-saved chart code for: {', '.join(_changed_imgs[:4])} ({time.strftime('%Y-%m-%d %H:%M:%S')})\n"
                    _tmp_lc = WORKSPACE / ".last_chart.py.tmp"
                    _tmp_lc.write_text((_hdr + code)[:24_000], encoding="utf-8")
                    _tmp_lc.replace(WORKSPACE / ".last_chart.py")
                except Exception:
                    pass

        user_vars = sorted(k for k in shell.user_ns.keys() if not k.startswith("_") and k not in reserved)[:30]
        resources = _collect_container_resources(shell.user_ns, reserved)
        _send(
            {
                "type": "result",
                "id": exec_id,
                "ok": ok,
                "stdout": out_buf.getvalue(),
                "stderr": err_buf.getvalue(),
                "repr": result_repr,
                "files": _workspace_listing(is_owner=_CURRENT_IS_OWNER),
                "vars": user_vars,
                "resources": resources,
            }
        )


def _read_int_file(path: str) -> Optional[int]:
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="ignore").strip()
        if not raw or raw == "max":
            return None
        return int(raw)
    except Exception:
        return None


def _collect_container_resources(user_ns: dict[str, Any], reserved: set[str]) -> dict[str, Any]:
    """Sub-millisecond live container telemetry (cgroup v2/v1 RAM, PIDs, /tmp usage, heavy IPython vars)."""
    mem_used_b = _read_int_file("/sys/fs/cgroup/memory.current")
    mem_limit_b = _read_int_file("/sys/fs/cgroup/memory.max")
    if mem_used_b is None:
        mem_used_b = _read_int_file("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if mem_limit_b is None:
        _v1_lim = _read_int_file("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        if _v1_lim is not None and _v1_lim < (1 << 50):
            mem_limit_b = _v1_lim
    if mem_used_b is None:
        try:
            for ln in Path("/proc/self/status").read_text(encoding="utf-8", errors="ignore").splitlines():
                if ln.startswith("VmRSS:"):
                    parts = ln.split()
                    if len(parts) >= 2:
                        mem_used_b = int(parts[1]) * 1024
                    break
        except Exception:
            mem_used_b = 0

    mem_used_mb = round((mem_used_b or 0) / 1_048_576.0, 1)
    mem_limit_mb = round((mem_limit_b / 1_048_576.0), 1) if (mem_limit_b and mem_limit_b > 0) else 1024.0
    mem_pct = round((mem_used_mb / mem_limit_mb) * 100.0, 1) if mem_limit_mb > 0 else 0.0

    pids_cur = _read_int_file("/sys/fs/cgroup/pids.current")
    pids_limit = _read_int_file("/sys/fs/cgroup/pids.max")

    cgroup_mem_peak_b = _read_int_file("/sys/fs/cgroup/memory.peak")
    if cgroup_mem_peak_b is None:
        cgroup_mem_peak_b = _read_int_file("/sys/fs/cgroup/memory/memory.max_usage_in_bytes")
    cgroup_mem_peak_mb = round(cgroup_mem_peak_b / 1_048_576.0, 1) if (cgroup_mem_peak_b and cgroup_mem_peak_b > 0) else None

    cgroup_cpu_sec: Optional[float] = None
    try:
        cpu_stat = Path("/sys/fs/cgroup/cpu.stat").read_text(encoding="utf-8", errors="ignore")
        for ln in cpu_stat.splitlines():
            if ln.startswith("usage_usec "):
                cgroup_cpu_sec = round(int(ln.split()[1]) / 1_000_000.0, 3)
                break
    except Exception:
        pass

    tmp_used_mb = 0.0
    tmp_limit_mb = 256.0
    try:
        du = shutil.disk_usage("/tmp")
        tmp_used_mb = round(du.used / 1_048_576.0, 1)
        tmp_limit_mb = round(du.total / 1_048_576.0, 1)
    except Exception:
        pass

    heavy: list[tuple[int, str]] = []
    for k, v in list(user_ns.items()):
        if k.startswith("_") or k in reserved:
            continue
        tname = type(v).__name__
        try:
            if tname == "DataFrame" and hasattr(v, "shape"):
                r_cnt, c_cnt = int(v.shape[0]), int(v.shape[1])
                heavy.append((r_cnt * max(1, c_cnt), f"{k}(DF:{r_cnt}x{c_cnt})"))
            elif tname == "ndarray" and hasattr(v, "nbytes") and hasattr(v, "shape"):
                nb = int(v.nbytes)
                if nb >= 65536:
                    heavy.append((nb, f"{k}(arr:{'x'.join(str(x) for x in v.shape)},{nb / 1_048_576:.1f}MB)"))
            elif isinstance(v, (bytes, bytearray)) and len(v) >= 131072:
                heavy.append((len(v), f"{k}(bytes:{len(v) / 1_048_576:.1f}MB)"))
            elif isinstance(v, (list, dict, set, tuple)) and len(v) >= 100:
                heavy.append((len(v) * 64, f"{k}({tname}:{len(v)})"))
        except Exception:
            continue
    heavy.sort(key=lambda x: x[0], reverse=True)

    out_res: dict[str, Any] = {
        "mem_used_mb": mem_used_mb,
        "mem_limit_mb": mem_limit_mb,
        "mem_pct": mem_pct,
        "pids_cur": pids_cur if pids_cur is not None else 1,
        "pids_limit": pids_limit if pids_limit is not None else 96,
        "tmp_used_mb": tmp_used_mb,
        "tmp_limit_mb": tmp_limit_mb,
        "heavy_vars": [lbl for _, lbl in heavy[:5]],
    }
    if cgroup_cpu_sec is not None:
        out_res["cgroup_cpu_sec"] = cgroup_cpu_sec
    if cgroup_mem_peak_mb is not None:
        out_res["cgroup_mem_peak_mb"] = cgroup_mem_peak_mb
    return out_res


if __name__ == "__main__":
    main()
