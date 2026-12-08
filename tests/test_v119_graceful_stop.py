"""SIGTERM must reach run()'s finally (bot.stop: art drain and resume, DB close), 08.12."""

import subprocess
import sys
import textwrap


def test_sigterm_lets_shutdown_code_run():
    code = textwrap.dedent("""
        import asyncio, os, signal, sys
        sys.path.insert(0, ".")
        import uvicorn
        from slavik_bot.main import _Server

        async def app(scope, receive, send):
            pass

        async def main():
            server = _Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="off"))
            loop = asyncio.get_running_loop()
            loop.call_later(0.5, os.kill, os.getpid(), signal.SIGTERM)
            try:
                await server.serve()
            finally:
                await asyncio.sleep(0.2)          # shutdown work (the art drain) awaits after serve()
                print("FINALLY_RAN", flush=True)

        asyncio.run(main())
    """)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert "FINALLY_RAN" in r.stdout, (r.returncode, r.stderr[-500:])
    assert r.returncode == 0


def test_art_caption_names_a_defect_the_redraw_left():
    from slavik_bot.art_pipeline import qa_defect_note
    assert qa_defect_note("OK") == "" and qa_defect_note("ПЕРЕГЕНЕРИРОВАНО, проверка OK (было: x)") == ""
    assert qa_defect_note("") == "" and qa_defect_note("пропущена (ошибка проверки)") == ""
    v = ("ПЕРЕГЕНЕРИРОВАНО, но осталось: В третьем кадре за дверью появляется Мурка, хотя промпт запрещает её. "
         "При этом другое требование " + "очень " * 80 + "длинное.")
    note = qa_defect_note(v)
    assert note.startswith("Самопроверка: не всё вышло. В третьем кадре") and "Мурка" in note
    assert len(note) < 320
    assert qa_defect_note("НАЙДЕНО, перегенерация не удалась: Лишняя рука.").endswith("Лишняя рука.")
