/**
 * event_mapper.js
 * Maps Orchestrator SSE events to character state update objects
 * for the pixel-office visualization layer.
 */

/**
 * Map an orchestrator SSE event to a character state update object.
 *
 * @param {string} eventType
 * @param {object} eventData
 * @returns {object|null} - update object or null if event is not relevant
 */
export function mapEvent(eventType, eventData) {
  switch (eventType) {
    case 'agent.state_changed': {
      const { agent_id, status, job_type } = eventData;
      let state = 'IDLE';
      if (status === 'RUNNING') {
        if (job_type === 'patrol')   state = 'PATROL';
        else if (job_type === 'summarize') state = 'READING';
        else if (job_type === 'operator_message') state = 'SPEAKING';
        else state = 'ACTIVE';
      }
      return {
        type: 'state',
        agentId: agent_id,
        state,
        jobType: job_type,
        status,
      };
    }

    case 'agent.note_written': {
      const { agent_id, severity, content } = eventData;
      const isCritical = severity === 'critical' || severity === 'high';
      return {
        type: 'speak',
        agentId: agent_id,
        severity: severity || 'info',
        message: _preview(content),
        state: isCritical ? 'ALERT' : 'SPEAKING',
      };
    }

    case 'agent.summary_updated': {
      const { agent_id, level, scope_id } = eventData;
      const label = level === 3
        ? 'Global summary updated'
        : level === 2
          ? `Section summary updated: ${scope_id}`
          : `Asset summary updated: ${scope_id}`;
      return {
        type: 'speak',
        agentId: agent_id,
        message: label,
        state: 'SPEAKING',
        level,
        scopeId: scope_id,
      };
    }

    case 'agent.alert': {
      const { agent_id, severity, content } = eventData;
      return {
        type: 'alert',
        agentId: agent_id,
        severity: severity || 'high',
        message: _preview(content),
        state: 'ALERT',
      };
    }

    case 'permission.new': {
      const { agent_id } = eventData;
      return {
        type: 'wait',
        agentId: agent_id,
        state: 'WAITING',
        permissionId: eventData.id,
        toolType: eventData.tool_type,
      };
    }

    case 'permission.resolved': {
      const { agent_id, status } = eventData;
      const approved = status === 'APPROVED';
      return {
        type: 'resolve',
        agentId: agent_id,
        approved,
        state: 'IDLE',
        status,
      };
    }

    case 'agent.message': {
      const { agent_id, response, operator_message } = eventData;
      return {
        type: 'speak',
        agentId: agent_id,
        message: _preview(response || operator_message || 'Message received'),
        state: 'SPEAKING',
      };
    }

    default:
      return null;
  }
}

/**
 * Returns a short preview of a content string.
 */
function _preview(text, maxLen = 80) {
  if (!text) return '';
  const clean = String(text).replace(/\s+/g, ' ').trim();
  return clean.length > maxLen ? clean.slice(0, maxLen) + '…' : clean;
}
