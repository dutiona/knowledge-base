"""Tests for the OmniParser HTTP server handler."""

import base64
import json
import logging
import signal
import subprocess
import sys
from io import BytesIO, StringIO
from unittest.mock import MagicMock, patch

import pytest

from knowledge_base import _omniparser_server
from knowledge_base._omniparser_server import OmniParserHandler, _MAX_BODY_BYTES


def _make_handler(method: str, path: str, body: bytes = b"") -> OmniParserHandler:
    """Create an OmniParserHandler with a fake request."""
    request_line = f"{method} {path} HTTP/1.1\r\n"

    handler = OmniParserHandler.__new__(OmniParserHandler)
    handler.rfile = BytesIO(body)
    handler.wfile = BytesIO()
    handler.headers = {  # type: ignore[reportAttributeAccessIssue]  # test stub: dict duck-types the .get() the handler uses
        "Content-Length": str(len(body)),
        "Content-Type": "application/json",
    }
    handler.path = path
    handler.requestline = request_line.strip()
    handler.request_version = "HTTP/1.1"
    handler.command = method
    handler.client_address = ("127.0.0.1", 12345)
    handler.server = MagicMock()
    handler.close_connection = True

    # Capture responses
    return handler


class TestHealthEndpoint:
    def test_returns_200_with_omniparser_status(self):
        handler = _make_handler("GET", "/health")
        handler.do_GET()

        handler.wfile.seek(0)
        response = handler.wfile.read().decode()
        assert "200" in response
        assert '"status": "omniparser"' in response

    def test_models_loaded_reflects_state(self):
        handler = _make_handler("GET", "/health")

        with patch("knowledge_base._omniparser_server._omniparser_instance", None):
            handler.do_GET()

        handler.wfile.seek(0)
        response = handler.wfile.read().decode()
        assert '"models_loaded": false' in response


class TestParseEndpoint:
    def test_valid_request_returns_result(self):
        handler = _make_handler("POST", "/parse")

        image_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
        body = json.dumps({"image_base64": base64.b64encode(image_bytes).decode()}).encode()
        handler.rfile = BytesIO(body)
        handler.headers = {"Content-Length": str(len(body))}  # type: ignore[reportAttributeAccessIssue]  # test stub

        mock_result = {
            "elements": [{"text": "test"}],
            "image_size": {"w": 100, "h": 100},
        }
        with patch("knowledge_base._omniparser_server._parse_image", return_value=mock_result):
            handler.do_POST()

        handler.wfile.seek(0)
        response = handler.wfile.read().decode()
        assert "200" in response
        assert '"elements"' in response

    def test_invalid_json_returns_400(self):
        handler = _make_handler("POST", "/parse")

        body = b"not json at all"
        handler.rfile = BytesIO(body)
        handler.headers = {"Content-Length": str(len(body))}  # type: ignore[reportAttributeAccessIssue]  # test stub

        handler.do_POST()

        handler.wfile.seek(0)
        response = handler.wfile.read().decode()
        assert "400" in response

    def test_missing_image_base64_returns_400(self):
        handler = _make_handler("POST", "/parse")

        body = json.dumps({"wrong_field": "value"}).encode()
        handler.rfile = BytesIO(body)
        handler.headers = {"Content-Length": str(len(body))}  # type: ignore[reportAttributeAccessIssue]  # test stub

        handler.do_POST()

        handler.wfile.seek(0)
        response = handler.wfile.read().decode()
        assert "400" in response
        assert "image_base64" in response

    def test_oversized_body_returns_413(self):
        handler = _make_handler("POST", "/parse")

        handler.headers = {"Content-Length": str(_MAX_BODY_BYTES + 1)}  # type: ignore[reportAttributeAccessIssue]  # test stub

        handler.do_POST()

        handler.wfile.seek(0)
        response = handler.wfile.read().decode()
        assert "413" in response

    def test_parse_failure_returns_500(self):
        handler = _make_handler("POST", "/parse")

        image_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
        body = json.dumps({"image_base64": base64.b64encode(image_bytes).decode()}).encode()
        handler.rfile = BytesIO(body)
        handler.headers = {"Content-Length": str(len(body))}  # type: ignore[reportAttributeAccessIssue]  # test stub

        with patch(
            "knowledge_base._omniparser_server._parse_image",
            side_effect=RuntimeError("model crashed"),
        ):
            handler.do_POST()

        handler.wfile.seek(0)
        response = handler.wfile.read().decode()
        assert "500" in response

    def test_unknown_path_returns_404(self):
        handler = _make_handler("POST", "/unknown")
        handler.headers = {"Content-Length": "0"}  # type: ignore[reportAttributeAccessIssue]  # test stub

        handler.do_POST()

        handler.wfile.seek(0)
        response = handler.wfile.read().decode()
        assert "404" in response


def test_the_server_stops_when_asked(tmp_path):
    """Its handler runs on the thread that serves, where ``shutdown()`` would wait for itself."""
    argv = [sys.executable, str(_omniparser_server.__file__), "--port", "0", "--omniparser-path", str(tmp_path)]
    server = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)  # noqa: S603  # trusted argv
    try:
        assert server.stdout is not None
        assert b"OMNIPARSER_READY" in server.stdout.readline()
        server.terminate()
        assert server.wait(timeout=5) == 0
    finally:
        server.kill()
        server.wait()


class _OneWriterAtATime(StringIO):
    """A log stream SIGTERM reaches while it writes "Serving on". Like stderr, it refuses a nested write."""

    busy = False

    def write(self, text: str) -> int:
        if self.busy:
            raise RuntimeError("reentrant call")
        self.busy = True
        try:
            if "Serving on" in text:
                signal.raise_signal(signal.SIGTERM)
            return super().write(text)
        finally:
            self.busy = False


def test_a_signal_during_a_log_line_still_stops_the_server(tmp_path, monkeypatch):
    """The interrupted log call swallows an error of the handler's own logging, and with it the stop (#740)."""
    stream = _OneWriterAtATime()
    log = logging.StreamHandler(stream)
    monkeypatch.setattr(sys, "stderr", stream)
    monkeypatch.setattr(sys, "stdout", StringIO())
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(_omniparser_server, "HTTPServer", MagicMock())
    monkeypatch.setattr(_omniparser_server, "_omniparser_path", None)
    monkeypatch.setattr(_omniparser_server.logger, "level", logging.INFO)
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    _omniparser_server.logger.addHandler(log)
    try:
        with pytest.raises(SystemExit) as stopped:
            _omniparser_server.main(["--port", "0", "--omniparser-path", str(tmp_path)])
    finally:
        _omniparser_server.logger.removeHandler(log)
        for number, handler in before.items():
            signal.signal(number, handler)
    assert stopped.value.code == 0
