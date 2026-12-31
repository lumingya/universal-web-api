from app.core.stream_monitor import StreamMonitor


def test_no_output_dom_exit_timeout_defaults():
    sm = StreamMonitor.__new__(StreamMonitor)
    sm._image_config = {}
    sm._network_fallback_reason = "target stream response timeout"
    assert sm._no_output_dom_exit_timeout() == 12.0

    sm._network_fallback_reason = ""
    assert sm._no_output_dom_exit_timeout() == 30.0


def test_no_output_dom_exit_timeout_config_override():
    sm = StreamMonitor.__new__(StreamMonitor)
    sm._image_config = {"dom_no_output_timeout_seconds": 7.5}
    sm._network_fallback_reason = ""
    assert sm._no_output_dom_exit_timeout() == 7.5

    # Invalid or non-positive override falls back to safe default
    sm._image_config = {"dom_no_output_timeout_seconds": "bad"}
    assert sm._no_output_dom_exit_timeout() == 30.0
    sm._image_config = {"dom_no_output_timeout_seconds": 0}
    assert sm._no_output_dom_exit_timeout() == 30.0
