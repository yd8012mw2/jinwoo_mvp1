/**
 * REST poller — fetches data from the Orchestrator REST API.
 */

/**
 * Fetch all agent sessions from the orchestrator.
 * @param {string} orchestratorUrl - base URL e.g. "http://orchestrator:8080"
 * @returns {Promise<Array>}
 */
export async function fetchAgents(orchestratorUrl) {
  const url = `${orchestratorUrl}/api/agents`;
  try {
    const res = await fetch(url);
    if (!res.ok) {
      console.warn(`[RestPoller] fetchAgents returned ${res.status}`);
      return [];
    }
    return await res.json();
  } catch (err) {
    console.warn(`[RestPoller] fetchAgents error: ${err.message}`);
    return [];
  }
}

/**
 * Fetch recent notes from the orchestrator.
 * @param {string} orchestratorUrl
 * @param {number} limit
 * @returns {Promise<Array>}
 */
export async function fetchRecentNotes(orchestratorUrl, limit = 20) {
  const url = `${orchestratorUrl}/api/notes?limit=${limit}`;
  try {
    const res = await fetch(url);
    if (!res.ok) {
      console.warn(`[RestPoller] fetchRecentNotes returned ${res.status}`);
      return [];
    }
    return await res.json();
  } catch (err) {
    console.warn(`[RestPoller] fetchRecentNotes error: ${err.message}`);
    return [];
  }
}

/**
 * Fetch all sections from the orchestrator.
 * @param {string} orchestratorUrl
 * @returns {Promise<Array>}
 */
export async function fetchSections(orchestratorUrl) {
  const url = `${orchestratorUrl}/api/sections`;
  try {
    const res = await fetch(url);
    if (!res.ok) {
      console.warn(`[RestPoller] fetchSections returned ${res.status}`);
      return [];
    }
    return await res.json();
  } catch (err) {
    console.warn(`[RestPoller] fetchSections error: ${err.message}`);
    return [];
  }
}
