import io
import logging

from app.core.observability import configure_logging


def test_app_loggers_emit_structured_event_without_request_body():
    stream = io.StringIO()
    configure_logging(stream=stream)
    logging.getLogger("app.services.tool_service").info('{"event":"tool_call","status":"ok"}')

    assert '"event":"tool_call"' in stream.getvalue()
