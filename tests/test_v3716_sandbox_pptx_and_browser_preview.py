from __future__ import annotations

import io
import sys
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from slavik_bot.sandbox_project import ProjectCheckMixin


def test_render_preview_html_prefers_chromium_rpc_and_falls_back_to_weasyprint(tmp_path: Path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    html_file = ws / "app.html"
    html_file.write_text(
        "<!doctype html><html><body><h1 id='x'>Hi</h1><script>document.getElementById('x').textContent='OK'</script></body></html>",
        encoding="utf-8",
    )

    # 1. When RPC Chromium renderer succeeds, render_preview returns js_executed=True
    class FakeHostPreviewAPI(ProjectCheckMixin):
        @staticmethod
        def _workspace_dir() -> Path:
            return ws

        @staticmethod
        def _rpc_invoke(method: str, **kwargs):
            assert method == "render_html_browser"
            assert kwargs["path"] == "app.html"
            out_p = ws / kwargs["output"]
            buf = io.BytesIO()
            Image.new("RGB", (kwargs["width"], kwargs["height"]), (15, 20, 35)).save(buf, format="PNG")
            out_p.write_bytes(buf.getvalue())
            return {
                "ok": True,
                "path": f"/workspace/{out_p.name}",
                "width": kwargs["width"],
                "height": kwargs["height"],
                "bytes": out_p.stat().st_size,
                "renderer": "chromium_headless",
                "js_executed": True,
            }

    api = FakeHostPreviewAPI()
    res = api.render_preview("app.html", output="shot.png", viewport=(900, 600))
    assert res["ok"] is True
    assert res["renderer"] == "chromium_headless"
    assert res["js_executed"] is True
    assert res["width"] == 900 and res["height"] == 600
    assert (ws / "shot.png").is_file()

    # 2. When Chromium RPC reports unavailable, gracefully falls back to WeasyPrint (js_executed=False)
    class FakePix:
        def save(self, dst: str) -> None:
            Image.new("RGB", (640, 480), (30, 30, 30)).save(dst, format="PNG")

    class FakePage:
        def get_pixmap(self, dpi: int = 144):
            return FakePix()

    class FakeDoc:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def __len__(self):
            return 1
        def __getitem__(self, idx):
            return FakePage()

    class FakeWPHTML:
        def __init__(self, filename=None, base_url=None):
            self.filename = filename
        def write_pdf(self, dst: str, stylesheets=None):
            Path(dst).write_bytes(b"%PDF-1.4 fake")

    monkeypatch.setitem(sys.modules, "fitz", SimpleNamespace(open=lambda p: FakeDoc()))
    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=FakeWPHTML, CSS=lambda string="": string))

    class FakeUnavailableAPI(ProjectCheckMixin):
        @staticmethod
        def _workspace_dir() -> Path:
            return ws

        @staticmethod
        def _rpc_invoke(method: str, **kwargs):
            return {"ok": False, "error": "chromium_unavailable"}

    res_fb = FakeUnavailableAPI().render_preview("app.html", output="shot_fb.png", viewport=(640, 480))
    assert res_fb["ok"] is True
    assert res_fb["renderer"] == "weasyprint"
    assert res_fb["js_executed"] is False
    assert (ws / "shot_fb.png").is_file()
