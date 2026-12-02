"""
Unit tests for the HTTP/2 flow-control state machine used by the httpx
HTTP/2 transport stack (``h2`` windows and connection accounting).

These tests are deliberately socket-free and deterministic: they drive the
same ``h2`` state objects that ``httpcore.AsyncHTTP2Connection`` builds on,
and assert on observable window sizes and decoded protocol events.  They
protect the flow-control invariants that the multiplexed stream-reset and
GOAWAY lifecycle tests in ``test_http2_stream_lifecycle.py`` rely on:

* window consumption / replenishment stays within RFC 7540 bounds;
* a exhausted send window blocks until a WINDOW_UPDATE reopens it;
* resetting one stream leaves every other stream's flow-control window
  untouched;
* receiving GOAWAY moves the connection state machine to CLOSED, which is the
  predicate the connection pool uses to discard a dead connection.
"""

from __future__ import annotations

import pytest

pytest.importorskip("h2")

import h2.config  # noqa: E402
import h2.connection  # noqa: E402
import h2.errors  # noqa: E402
import h2.events  # noqa: E402
import h2.exceptions  # noqa: E402
import h2.settings  # noqa: E402
from h2.windows import LARGEST_FLOW_CONTROL_WINDOW, WindowManager  # noqa: E402


def _pair(
    server_initial_window: int | None = None,
) -> tuple[h2.connection.H2Connection, h2.connection.H2Connection]:
    """Build two connected in-memory h2 endpoints with the handshake done."""
    client = h2.connection.H2Connection(
        config=h2.config.H2Configuration(client_side=True)
    )
    server = h2.connection.H2Connection(
        config=h2.config.H2Configuration(client_side=False)
    )
    if server_initial_window is not None:
        server.local_settings = h2.settings.Settings(
            client=False,
            initial_values={
                h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: (server_initial_window)
            },
        )

    client.initiate_connection()
    server.receive_data(client.data_to_send())

    server.initiate_connection()
    client.receive_data(server.data_to_send())

    # Exchange the remaining SETTINGS ACKs.
    server.receive_data(client.data_to_send())
    client.receive_data(server.data_to_send())
    return client, server


# ---------------------------------------------------------------------------
# WindowManager state transitions
# ---------------------------------------------------------------------------


def test_window_manager_starts_at_full_window() -> None:
    manager = WindowManager(65535)
    assert manager.max_window_size == 65535
    assert manager.current_window_size == 65535
    # No application-processed bytes means no WINDOW_UPDATE is owed.
    assert manager.process_bytes(0) is None


def test_window_consumption_shrinks_window() -> None:
    manager = WindowManager(65535)
    manager.window_consumed(1000)
    assert manager.current_window_size == 64535

    manager.window_opened(1000)
    assert manager.current_window_size == 65535


def test_window_consumption_beyond_zero_is_rejected() -> None:
    manager = WindowManager(16)
    manager.window_consumed(16)
    assert manager.current_window_size == 0
    with pytest.raises(h2.exceptions.FlowControlError, match="below 0"):
        manager.window_consumed(1)


def test_window_opening_beyond_rfc_max_is_rejected() -> None:
    manager = WindowManager(100)
    with pytest.raises(h2.exceptions.FlowControlError, match="mustn't exceed"):
        manager.window_opened(LARGEST_FLOW_CONTROL_WINDOW)


def test_process_bytes_emits_update_when_small_window_is_exhausted() -> None:
    # Mirrors a stream whose advertised initial window is 4096 bytes and
    # whose peer has consumed all of it.
    manager = WindowManager(4096)
    manager.window_consumed(4096)
    assert manager.current_window_size == 0

    increment = manager.process_bytes(4096)
    assert increment == 4096
    # process_bytes() applies the replenishment to the window state.
    assert manager.current_window_size == 4096


def test_process_bytes_emits_update_at_half_window_threshold() -> None:
    manager = WindowManager(65535)
    consumed = 32768
    manager.window_consumed(consumed)
    assert manager.current_window_size == 65535 - consumed

    increment = manager.process_bytes(consumed)
    assert increment == consumed
    assert manager.current_window_size == 65535


# ---------------------------------------------------------------------------
# H2Connection flow-control accounting over an in-memory pair
# ---------------------------------------------------------------------------


def test_send_window_exhausts_and_window_update_reopens_it() -> None:
    client, server = _pair(server_initial_window=1024)

    client.send_headers(
        1,
        [
            (b":method", b"GET"),
            (b":path", b"/flow"),
            (b":authority", b"example.org"),
            (b":scheme", b"http"),
        ],
        end_stream=False,
    )
    server.receive_data(client.data_to_send())

    # The server's SETTINGS advertised a 1024-byte stream window.
    assert client.local_flow_control_window(1) == 1024

    client.send_data(1, b"x" * 1024)
    assert client.local_flow_control_window(1) == 0

    events = server.receive_data(client.data_to_send())
    data_events = [e for e in events if isinstance(e, h2.events.DataReceived)]
    assert len(data_events) == 1
    assert data_events[0].stream_id == 1
    assert data_events[0].flow_controlled_length == 1024

    # The server acknowledges the processed bytes, which prepares a
    # WINDOW_UPDATE frame reopening the stream window.
    server.acknowledge_received_data(data_events[0].flow_controlled_length, 1)
    update_bytes = server.data_to_send()
    assert update_bytes  # a WINDOW_UPDATE frame was emitted

    client_events = client.receive_data(update_bytes)
    updates = [e for e in client_events if isinstance(e, h2.events.WindowUpdated)]
    assert len(updates) == 1
    assert updates[0].stream_id == 1
    assert updates[0].delta == 1024
    assert client.local_flow_control_window(1) == 1024


def test_reset_on_one_stream_leaves_other_stream_windows_intact() -> None:
    client, server = _pair()

    for stream_id in (1, 3):
        client.send_headers(
            stream_id,
            [
                (b":method", b"GET"),
                (b":path", f"/s{stream_id}".encode()),
                (b":authority", b"example.org"),
                (b":scheme", b"http"),
            ],
            end_stream=False,
        )
    server.receive_data(client.data_to_send())

    # Both streams start with the default 65535-byte window.
    assert client.local_flow_control_window(1) == 65535
    assert client.local_flow_control_window(3) == 65535

    # The server resets stream 1 with INTERNAL_ERROR.
    server.reset_stream(1, h2.errors.ErrorCodes.INTERNAL_ERROR)
    reset_events = client.receive_data(server.data_to_send())
    resets = [e for e in reset_events if isinstance(e, h2.events.StreamReset)]
    assert len(resets) == 1
    assert resets[0].stream_id == 1
    assert int(resets[0].error_code or 0) == int(h2.errors.ErrorCodes.INTERNAL_ERROR)

    # The connection and the unrelated stream 3 remain healthy.
    assert client.state_machine.state == h2.connection.ConnectionState.CLIENT_OPEN
    assert client.local_flow_control_window(3) == 65535

    # Stream 3 can still carry data and the server receives it.
    client.send_data(3, b"other-stream-payload")
    events = server.receive_data(client.data_to_send())
    data_events = [e for e in events if isinstance(e, h2.events.DataReceived)]
    assert any(
        e.stream_id == 3 and e.data == b"other-stream-payload" for e in data_events
    )


def test_goaway_transitions_connection_state_to_closed() -> None:
    client, server = _pair()

    server.close_connection(last_stream_id=3, error_code=h2.errors.ErrorCodes.NO_ERROR)
    events = client.receive_data(server.data_to_send())
    terminated = [e for e in events if isinstance(e, h2.events.ConnectionTerminated)]
    assert len(terminated) == 1
    assert terminated[0].last_stream_id == 3
    assert int(terminated[0].error_code or 0) == 0

    # httpcore's AsyncHTTP2Connection.is_available() rejects a connection
    # whose h2 state machine is CLOSED, so the pool must not reuse it.
    assert client.state_machine.state == h2.connection.ConnectionState.CLOSED


def test_acknowledging_data_on_a_closed_stream_does_not_raise() -> None:
    client, server = _pair()
    client.send_headers(
        1,
        [
            (b":method", b"GET"),
            (b":path", b"/"),
            (b":authority", b"example.org"),
            (b":scheme", b"http"),
        ],
        end_stream=False,
    )
    server.receive_data(client.data_to_send())
    client.send_data(1, b"abc")
    events = server.receive_data(client.data_to_send())
    data_event = next(e for e in events if isinstance(e, h2.events.DataReceived))

    # Reset the stream server-side, then acknowledge the already-received
    # data.  h2 must tolerate acknowledging a stream that is gone.
    server.reset_stream(1, h2.errors.ErrorCodes.CANCEL)
    server.data_to_send()  # drain the RST frame
    server.acknowledge_received_data(data_event.flow_controlled_length, 1)
    # The call above must not raise; any pending frames can be drained.
    server.data_to_send()
