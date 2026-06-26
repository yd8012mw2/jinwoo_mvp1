/**
 * SSE client with exponential backoff reconnection.
 * Uses the 'eventsource' npm package.
 */

import EventSource from 'eventsource';

const MIN_BACKOFF_MS = 1000;
const MAX_BACKOFF_MS = 30000;

/**
 * Create an SSE client that connects to `url` and calls `onEvent(eventType, data)`.
 * Returns { connect, disconnect }.
 */
export function createSSEClient(url, onEvent) {
  let _source = null;
  let _backoff = MIN_BACKOFF_MS;
  let _reconnectTimer = null;
  let _disconnected = false;

  function connect() {
    _disconnected = false;

    if (_source) {
      _source.close();
      _source = null;
    }

    console.log(`[SSEClient] Connecting to ${url}`);
    _source = new EventSource(url);

    _source.onopen = () => {
      console.log(`[SSEClient] Connected to ${url}`);
      _backoff = MIN_BACKOFF_MS; // reset on success
    };

    _source.onerror = (err) => {
      console.warn(`[SSEClient] Connection error, reconnecting in ${_backoff}ms`);
      _source.close();
      _source = null;

      if (!_disconnected) {
        _reconnectTimer = setTimeout(() => {
          _backoff = Math.min(_backoff * 2, MAX_BACKOFF_MS);
          connect();
        }, _backoff);
      }
    };

    // Listen for all named events dispatched by the orchestrator
    const EVENT_TYPES = [
      'connected',
      'ping',
      'agent.state_changed',
      'agent.note_written',
      'agent.summary_updated',
      'agent.alert',
      'agent.message',
      'permission.new',
      'permission.resolved',
      'hitl.message_queued',
      'settings.updated',
    ];

    EVENT_TYPES.forEach(eventType => {
      _source.addEventListener(eventType, (e) => {
        try {
          const data = JSON.parse(e.data);
          onEvent(eventType, data);
        } catch (parseErr) {
          console.warn(`[SSEClient] Failed to parse event '${eventType}':`, parseErr.message);
        }
      });
    });

    // Fallback: catch any unnamed message events
    _source.onmessage = (e) => {
      try {
        const data = JSON.parse(e.data);
        const eventType = data.event || 'message';
        onEvent(eventType, data.data !== undefined ? data.data : data);
      } catch {}
    };
  }

  function disconnect() {
    _disconnected = true;
    if (_reconnectTimer) {
      clearTimeout(_reconnectTimer);
      _reconnectTimer = null;
    }
    if (_source) {
      _source.close();
      _source = null;
    }
    console.log(`[SSEClient] Disconnected from ${url}`);
  }

  return { connect, disconnect };
}
