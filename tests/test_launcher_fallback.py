"""Regression: the default-browser fallback must not stop the server it opens."""
import asyncio
import urllib.request

import launcher


class _ExitedChild:
    def poll(self):
        return 0


async def test_default_browser_fallback_keeps_server_running(tmp_path):
    opened = []
    original_launch = launcher._launch_browser
    original_open = launcher._open_default_browser
    launcher._launch_browser = lambda url: _ExitedChild()
    launcher._open_default_browser = opened.append
    task = asyncio.create_task(launcher.run(0, tmp_path / "data"))
    try:
        for _ in range(100):
            if opened:
                break
            await asyncio.sleep(0.05)
        assert opened, "the browser app-mode child exited, but the fallback did not open"
        await asyncio.sleep(0.3)
        assert not task.done(), "launcher stopped the server right after the fallback opened"
        body = await asyncio.to_thread(
            lambda: urllib.request.urlopen(opened[0] + "api/health", timeout=2).read().decode("utf-8")
        )
        assert "ScriptPlayground" in body
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        launcher._launch_browser = original_launch
        launcher._open_default_browser = original_open
