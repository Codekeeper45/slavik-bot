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
            # Signal handling and graceful shutdown do not require a TCP listener.
            # Keep the real server lifecycle even in a sandbox denying bind().
            loop = asyncio.get_running_loop()
            loop.call_later(0.5, os.kill, os.getpid(), signal.SIGTERM)
            try:
                await server.serve(sockets=[])
            finally:
                await asyncio.sleep(0.2)          # shutdown work (the art drain) awaits after serve()
                print("FINALLY_RAN", flush=True)

        asyncio.run(main())
    """)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert "FINALLY_RAN" in r.stdout, (r.returncode, r.stderr[-500:])
    assert r.returncode == 0
