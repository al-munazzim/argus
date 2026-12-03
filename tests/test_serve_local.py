"""The dashboard and Datasette must never expose the private Argus DB publicly."""
import contextlib
import io
import os
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ARGUS_PATH = Path(__file__).resolve().parents[1] / "bin" / "argus"
argus = SourceFileLoader("argus_serve_cli", str(ARGUS_PATH)).load_module()


class TestServeLocal(unittest.TestCase):
    def test_dashboard_and_datasette_bind_loopback_only(self):
        addresses = []
        commands = []
        class FakeServer:
            def __init__(self, address, handler):
                addresses.append(address)
            def __enter__(self):
                return self
            def __exit__(self, *_):
                return False
            def serve_forever(self):
                raise KeyboardInterrupt
        class FakeProcess:
            def terminate(self):
                pass
        def fake_popen(command, **_):
            commands.append(command)
            return FakeProcess()
        original_cwd = os.getcwd()
        try:
            with patch("http.server.HTTPServer", FakeServer), patch.object(argus.subprocess, "Popen", fake_popen), contextlib.redirect_stdout(io.StringIO()):
                argus.cmd_serve(SimpleNamespace(port=8100))
        finally:
            os.chdir(original_cwd)
        self.assertEqual(addresses[0][0], "127.0.0.1")
        self.assertEqual(commands[0][commands[0].index("-h") + 1], "127.0.0.1")
