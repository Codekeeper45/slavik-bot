"""
Persistent IPython REPL worker running INSIDE the locked-down Docker sandbox container.
Communicates with the trusted Slavik host process exclusively over stdio JSON-RPC.
No secrets, no network, no host filesystem access — every external capability routes
through explicit RPC calls to the host.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import traceback
import uuid
from pathlib import Path
from typing import Any

from IPython.core.interactiveshell import InteractiveShell

ORIG_STDIN = sys.__stdin__
ORIG_STDOUT = sys.__stdout__
ORIG_STDERR = sys.__stderr__

WORKSPACE = Path("/workspace")


def _rpc_call(method: str, **kwargs: Any) -> Any:
    """Invoke a host-side capability over the stdio JSON-RPC bridge."""
    req_id = uuid.uuid4().hex[:10]
    payload = {"type": "rpc", "req_id": req_id, "method": method, "args": kwargs}
    ORIG_STDOUT.write(json.dumps(payload, ensure_ascii=False) + "\n")
    ORIG_STDOUT.flush()

    while True:
        line = ORIG_STDIN.readline()
        if not line:
            raise RuntimeError("Host RPC channel closed")
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if msg.get("type") == "rpc_res" and msg.get("req_id") == req_id:
            if not msg.get("ok"):
                raise RuntimeError(msg.get("error") or f"RPC {method} failed")
            return msg.get("result")


class SlavikSandboxAPI:
    """Capability-based SDK pre-loaded inside the persistent IPython REPL."""

    # --- AI & Generation ---
    def generate_image(
        self,
        prompt: str,
        refs: list[str] | None = None,
        use_prompt_master: bool = True,
        filename: str = "",
    ) -> str:
        """Generate an image via Slavik's art pipeline (Prompt Master + refs + Visual QA). Returns /workspace path."""
        return str(
            _rpc_call(
                "generate_image",
                prompt=prompt,
                refs=list(refs or []),
                use_prompt_master=bool(use_prompt_master),
                filename=filename,
            )
        )

    def vision(self, path_or_msg_id: str | int, question: str = "Подробно опиши изображение и текст на нём.") -> str:
        """Analyze an image from /workspace/<file> or a Telegram chat message #id using Vision LLM."""
        return str(_rpc_call("vision", target=path_or_msg_id, question=question))

    def llm(self, prompt: str, model: str = "", temperature: float = 0.4) -> str:
        """Ask Slavik's auxiliary LLM for summarization, translation, JSON extraction, or sub-reasoning."""
        return str(_rpc_call("llm", prompt=prompt, model=model, temperature=float(temperature)))

    # --- Web Search & Extraction ---
    def web_search(
        self,
        query: str,
        topic: str = "general",
        time_range: str = "",
        max_results: int = 5,
        search_depth: str = "basic",
    ) -> dict[str, Any]:
        """Search the web via Tavily (general or news)."""
        return _rpc_call(
            "web_search",
            query=query,
            topic=topic,
            time_range=time_range,
            max_results=int(max_results),
            search_depth=search_depth,
        )

    def web_extract(self, urls: list[str] | str) -> dict[str, Any]:
        """Extract full markdown text from 1..5 URLs via Tavily / HTTP."""
        u_list = [urls] if isinstance(urls, str) else list(urls)
        return _rpc_call("web_extract", urls=u_list[:5])

    def web_crawl(self, url: str, instructions: str = "") -> dict[str, Any]:
        """Crawl a website section via Tavily."""
        return _rpc_call("web_crawl", url=url, instructions=instructions)

    def web_map(self, url: str) -> dict[str, Any]:
        """Return URL sitemap of a website via Tavily."""
        return _rpc_call("web_map", url=url)

    def fetch_url(self, url: str) -> str:
        """Fetch raw cleaned text/JSON of a public URL (SSRF-guarded)."""
        return str(_rpc_call("fetch_url", url=url))

    # --- Telegram Chat Inspection & History ---
    def chat_search(
        self, query: str = "", sender: str = "", media_filter: str = "all", limit: int = 20
    ) -> list[dict[str, Any]]:
        """Search chat history (SQLite + live Telegram). media_filter: all|photo|document|voice|video."""
        return _rpc_call(
            "chat_search", query=query, sender=sender, media_filter=media_filter, limit=int(limit)
        )

    def chat_context(self, msg_id: int, before: int = 6, after: int = 6) -> list[dict[str, Any]]:
        """Read surrounding messages before & after #msg_id in this chat."""
        return _rpc_call("chat_context", msg_id=int(msg_id), before=int(before), after=int(after))

    def chat_semantic_search(self, query: str, limit: int = 60) -> str:
        """Semantic (meaning-based) search over recent chat messages."""
        return str(_rpc_call("chat_semantic_search", query=query, limit=int(limit)))

    # --- Media, Avatars & Sending to THIS Chat ---
    def download_chat_media(self, msg_id: int, filename: str = "") -> str:
        """Download photo/sticker/GIF/video/voice/document from #msg_id into /workspace and return path."""
        return str(_rpc_call("download_chat_media", msg_id=int(msg_id), filename=filename))

    def download_avatar(self, user_ref: str | int = "sender", filename: str = "") -> str:
        """Download Telegram avatar of 'sender', @username, or user_id into /workspace."""
        return str(_rpc_call("download_avatar", user_ref=user_ref, filename=filename))

    def send_photo(self, path: str, caption: str = "") -> dict[str, Any]:
        """Send an image from /workspace to the current chat."""
        return _rpc_call("send_photo", path=str(path), caption=str(caption))

    def send_file(self, path: str, caption: str = "", voice_note: bool = False) -> dict[str, Any]:
        """Send any file (image, PDF, GIF, video, audio, zip) from /workspace to the current chat."""
        return _rpc_call("send_file", path=str(path), caption=str(caption), voice_note=bool(voice_note))

    def send_voice(self, text: str, voice_id: str = "") -> dict[str, Any]:
        """Synthesize TTS voice note and send to the current chat."""
        return _rpc_call("send_voice", text=str(text), voice_id=str(voice_id))

    def send_sticker(self, doc_id: int) -> dict[str, Any]:
        """Send an approved sticker from Slavik's library."""
        return _rpc_call("send_sticker", doc_id=int(doc_id))

    def react(self, msg_id: int, emoji: str) -> dict[str, Any]:
        """React to a message in the current chat."""
        return _rpc_call("react", msg_id=int(msg_id), emoji=str(emoji))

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
        """Read a participant's dossier by user_id, @username, or display name."""
        return _rpc_call("get_dossier", target=target)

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

    def help_api(self) -> str:
        methods = [
            "generate_image(prompt, refs=None, use_prompt_master=True)",
            "vision(path_or_msg_id, question=...)",
            "llm(prompt, model='')",
            "web_search(query, topic='general', time_range='', max_results=5)",
            "web_extract(urls) / web_crawl(url, instructions='') / web_map(url) / fetch_url(url)",
            "chat_search(query, sender='', media_filter='all', limit=20)",
            "chat_context(msg_id, before=6, after=6) / chat_semantic_search(query)",
            "download_chat_media(msg_id, filename='') / download_avatar(user_ref='sender')",
            "send_photo(path, caption='') / send_file(path, caption='') / send_voice(text)",
            "save_media(msg_id_or_path, title, tags='', note='') / list_media(query='') / send_saved_media(media_id, caption='')",
            "remember_user(target, fact) / get_dossier(target) / save_memory(title, content, ...) / search_memory(query)",
        ]
        return "Available sandbox capabilities:\n- " + "\n- ".join(methods)


def main() -> None:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    os.chdir(WORKSPACE)

    shell = InteractiveShell()
    shell.colors = "NoColor"

    api = SlavikSandboxAPI()
    ns: dict[str, Any] = {
        "api": api,
        "bot": api,
        "WORKSPACE": str(WORKSPACE),
        "Path": Path,
        "json": json,
        "os": os,
    }
    # Bind every SDK method directly as a top-level function for effortless Unharnessed coding
    for name in dir(api):
        if not name.startswith("_"):
            ns[name] = getattr(api, name)
    shell.push(ns)

    # Signal ready to host
    ORIG_STDOUT.write(json.dumps({"type": "ready"}) + "\n")
    ORIG_STDOUT.flush()

    while True:
        line = ORIG_STDIN.readline()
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
            ORIG_STDOUT.write(json.dumps({"type": "pong"}) + "\n")
            ORIG_STDOUT.flush()
            continue
        if req.get("type") != "exec":
            continue

        exec_id = req.get("id", "0")
        code = req.get("code", "")
        ctx = req.get("context") or {}
        shell.push(
            {
                "CHAT_ID": ctx.get("chat_id"),
                "CHAT_TITLE": ctx.get("chat_title", ""),
                "SENDER_ID": ctx.get("sender_id"),
                "SENDER_NAME": ctx.get("sender_name", ""),
                "SENDER_USERNAME": ctx.get("sender_username", ""),
                "MSG_ID": ctx.get("msg_id"),
            }
        )

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        ok = True
        result_repr = ""
        try:
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                res = shell.run_cell(code, store_history=True)
            if res.error_before_exec:
                ok = False
                err_buf.write("".join(traceback.format_exception(res.error_before_exec)))
            elif res.error_in_exec:
                ok = False
                err_buf.write("".join(traceback.format_exception(res.error_in_exec)))
            elif res.result is not None:
                result_repr = repr(res.result)[:3000]
        except Exception:
            ok = False
            err_buf.write(traceback.format_exc())

        files = sorted(
            [p.name for p in WORKSPACE.iterdir() if not p.name.startswith(".")]
        )[:40]
        user_vars = sorted(
            k
            for k in shell.user_ns.keys()
            if not k.startswith("_")
            and k not in ns
            and k not in ("In", "Out", "get_ipython", "exit", "quit", "open", "CHAT_ID", "CHAT_TITLE", "SENDER_ID", "SENDER_NAME", "SENDER_USERNAME", "MSG_ID")
        )[:30]

        resp = {
            "type": "result",
            "id": exec_id,
            "ok": ok,
            "stdout": out_buf.getvalue()[:12000],
            "stderr": err_buf.getvalue()[:4000],
            "repr": result_repr,
            "files": files,
            "vars": user_vars,
        }
        ORIG_STDOUT.write(json.dumps(resp, ensure_ascii=False) + "\n")
        ORIG_STDOUT.flush()


if __name__ == "__main__":
    main()
