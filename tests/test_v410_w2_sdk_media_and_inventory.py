"""SDK contract against real Python helpers, ffmpeg and SQLite, offline Telegram."""
import ast
import hashlib
import inspect
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from slavik_bot import capabilities as cap, sandbox_worker as worker
from slavik_bot.sandbox_repl import SandboxManager, SandboxScope
from slavik_bot.tool_domains.sandbox_bridge import _stage_bytes_fd_safe
from slavik_bot.workspace_inventory import WorkspaceInventory
from test_v410_w12_work_state_and_batch_manifest import db, executor


def test_catalog_contract(tmp_path, monkeypatch):
    sb = SandboxManager(tmp_path, tmp_path / "worker.py")
    avail = cap.sdk_availability(chat=dict(allow_voice=0, allow_art=0))
    monkeypatch.setattr(worker, "_CURRENT_SDK_AVAILABILITY", avail)
    monkeypatch.setattr(worker, "_CURRENT_SCOPE_MODE", "project")
    api = worker.SlavikSandboxAPI()
    status = sb.get_env_status_text(SandboxScope(-42, 77, False, "project", "p"), chat=dict(allow_voice=0, allow_art=0))
    for text in (status, api.help_api()):
        for name in ("tts_to_file", "generate_art_to_file", "generate_arts_to_files", "toster_archive_query"):
            assert name not in text
        for name in ("stage_media", "audio_stats", "package_files", "probe_media", "look",
                     "output_target=project, send_file=staged, telegram_delivery=finalizer"):
            assert name in text
    all_flags = cap.sdk_availability(is_owner=True, toster_archive=True)
    for spec in cap.iter_python_sdk_specs(availability=all_flags, categorized_only=True):
        fn = getattr(api, spec.name)
        args = ast.parse("def " + spec.signature + ": pass").body[0].args
        assert [a.arg for a in args.args + args.kwonlyargs] == [
            k for k, v in inspect.signature(fn).parameters.items() if v.kind not in (2, 4)]
    assert "toster_archive_query" in cap.render_python_sdk_catalog(availability=all_flags)


def wav(path, samples):
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(samples.astype("<i2").tobytes())


def test_physical_metrics_and_pitch(tmp_path, monkeypatch):
    api = worker.SlavikSandboxAPI()
    monkeypatch.setattr(api, "_workspace_dir", lambda: tmp_path)
    wav(tmp_path / "tone.wav", 16384*np.sin(np.arange(16000)*440*np.pi/8000))
    wav(tmp_path / "silent.wav", np.zeros(16000))
    wav(tmp_path / "noise.wav", np.random.default_rng(4).integers(-30000,30000,16000))
    (tmp_path / "bad").write_bytes(b"invalid")
    tone, silent, noise, bad = api.audio_stats(["tone.wav","silent.wav","noise.wav","bad"], pitch=True)
    assert tone["decoded"] and tone["duration_sec"] == 1 and tone["channels"] == 1
    assert tone["sample_rate"] == 16000 and tone["clipped_samples"] == 0
    assert tone["rms_dbfs"] == pytest.approx(-9.03, abs=.02)
    assert tone["peak_dbfs"] == pytest.approx(-6.02, abs=.02)
    assert tone["pitch"]["median_hz"] == pytest.approx(440, abs=1)
    assert silent["silence"] == dict(threshold_dbfs=-55, ratio=1)
    assert silent["pitch"]["median_hz"] is noise["pitch"]["median_hz"] is None
    assert not bad["decoded"]


async def test_stage_message_and_inventory(db, tmp_path, monkeypatch):
    sb = SandboxManager(tmp_path, tmp_path / "worker.py")
    ex = executor(db, sb)
    wav(tmp_path / "tone.wav", np.zeros(16000))
    data = (tmp_path / "tone.wav").read_bytes()
    ex.ctx.client = SimpleNamespace(get_messages=AsyncMock(return_value=SimpleNamespace(id=42, media=True, sender_id=88)))
    monkeypatch.setattr("slavik_bot.media_cache.download_media_cached", AsyncMock(return_value=data))
    root = sb.workspace_for(-42)
    (root / "escape").symlink_to(tmp_path)
    before = WorkspaceInventory.snapshot(root)
    result = await ex._sandbox_rpc("stage_media", dict(source="#42", filename="input/a.wav"))
    assert result["bytes"] == len(data) and result["sha256"] == hashlib.sha256(data).hexdigest()
    assert result["probe"]["duration_sec"] == 1
    assert result["probe"]["sample_rate"] == 16000 and result["mime"] == "audio/wav"
    assert await db.conn.execute_fetchall("SELECT 1 FROM work_sources WHERE object_id=? AND subject_id=88",
                                           (result["artifact_id"],))
    after = WorkspaceInventory.snapshot(root)
    assert len(WorkspaceInventory.diff(before,after).created) == 1
    (root / "input/a.wav").write_bytes(b"x")
    diff = WorkspaceInventory.diff(after, WorkspaceInventory.snapshot(root))
    assert len(diff.modified) == 1 and "available=1" in WorkspaceInventory.describe(diff)
    for bad in ("escape/leak", "input/../file", "/etc/bad"):
        with pytest.raises((ValueError, OSError)):
            _stage_bytes_fd_safe(root, bad, b"bad")
    with pytest.raises(PermissionError):
        await ex._sandbox_rpc("stage_media", dict(source=dict(kind="message",chat_id=-1,msg_id=42)))
    assert not (tmp_path / "leak").exists()


async def test_vault_and_avatar_sources(db, tmp_path):
    ex = executor(db, SandboxManager(tmp_path, tmp_path / "worker.py"))
    root = ex.ctx.sandbox.workspace_for(-42)
    wav(tmp_path / "vault.wav", np.zeros(16000))
    vid = await db.save_media_item(-42, 123, "audio", "", "", "", "",
                                   str(tmp_path / "vault.wav"), "audio/wav", added_by=81)
    staged = await ex._sandbox_rpc("stage_media", dict(source=f"vault:{vid}"))
    assert staged["source"]["subject_id"] == 81 and (root / f"vault_{vid}.wav").exists()
    with pytest.raises(PermissionError):
        await executor(db, ex.ctx.sandbox, chat=-43)._sandbox_rpc("stage_media", dict(source=f"vault:{vid}"))
    ex.ctx.avatar_catalog = SimpleNamespace(resolve=AsyncMock(return_value=(
        78, 999, b"avatar", "image/jpeg", {"ref":"A-1","index":0})))
    avatar = await ex._sandbox_rpc("stage_media", dict(source="A-1"))
    assert avatar["source"]["photo_id"] == 999 and avatar["source"]["subject_id"] == 78
    assert avatar["artifact_id"] != "A-1"


async def test_twelve_wavs_batch_and_archive(db, tmp_path, monkeypatch):
    import zipfile
    ex = executor(db, SandboxManager(tmp_path, tmp_path / "worker.py"))
    root = ex.ctx.sandbox.workspace_for(-42)
    api = worker.SlavikSandboxAPI()
    monkeypatch.setattr(api, "_workspace_dir", lambda: root)
    names = [f"tone_{i:02d}.wav" for i in range(12)]
    batch = await ex._sandbox_rpc("batch_create", dict(items=names))
    for i, name in enumerate(names):
        wav(root / name, 16384*np.sin(np.arange(3200)*2*np.pi*(300+20*i)/16000))
    stats = api.audio_stats(names, pitch=True)
    assert all(s["decoded"] and abs(s["pitch"]["median_hz"]-(300+20*i)) < 1 for i,s in enumerate(stats))
    result = await ex._sandbox_rpc("batch_record_many",dict(batch_id=batch["id"],records=[
        dict(item_id=name,status="completed",metrics=s,output_refs=[s["path"]]) for name,s in zip(names,stats)]))
    assert result["completed"] == result["verified_files"] == 12
    archive = api.package_files(names,output="tones.zip")
    assert archive["archive_verified"]
    with zipfile.ZipFile(root / "tones.zip") as z:
        assert sorted(z.namelist()) == names and not z.testzip()
