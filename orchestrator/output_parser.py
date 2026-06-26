"""Output parser for SOC agent responses using regex-based XML tag extraction."""

import re
import logging
from typing import Any

logger = logging.getLogger(__name__)


class OutputParser:
    """Parses XML-style tags from SOC agent response text."""

    # Patterns for parsing SOC tags
    NOTE_PATTERN = re.compile(
        r'<soc:note\s+([^>]*)>(.*?)</soc:note>',
        re.DOTALL | re.IGNORECASE,
    )
    SUMMARY_UPDATE_PATTERN = re.compile(
        r'<soc:summary_update_requested\s+([^/]*)/?>',
        re.IGNORECASE,
    )
    ACTION_PATTERN = re.compile(
        r'<soc:action\s+([^/]*)/?>',
        re.IGNORECASE,
    )
    # L3 → L1/L2 delegation: <soc:dispatch target="l1-asset-linux-01" task="..." />
    DISPATCH_PATTERN = re.compile(
        r'<soc:dispatch\s+([^/]*)/?>',
        re.IGNORECASE,
    )
    ATTR_PATTERN = re.compile(
        r'(\w+)=["\']([^"\']*)["\']',
    )

    def _parse_attrs(self, attr_string: str) -> dict[str, str]:
        """Parse XML-style attribute string into a dict."""
        return dict(self.ATTR_PATTERN.findall(attr_string))

    def parse(self, agent_id: str, session_id: str, response_text: str) -> dict[str, Any]:
        """
        Parse XML-style tags from response text.

        Returns:
            {
                "notes": [...],
                "summary_update_requests": [...],
                "actions": [...],
            }
        """
        if not response_text:
            return {"notes": [], "summary_update_requests": [], "actions": [], "dispatches": []}

        notes = []
        summary_update_requests = []
        actions = []

        # Parse <soc:note asset_id="..." severity="...">content</soc:note>
        for match in self.NOTE_PATTERN.finditer(response_text):
            attr_string = match.group(1)
            content = match.group(2).strip()
            attrs = self._parse_attrs(attr_string)

            note = {
                "asset_id": attrs.get("asset_id", ""),
                "section_id": attrs.get("section_id", ""),
                "severity": attrs.get("severity", "info"),
                "tags": attrs.get("tags", None),
                "content": content,
                "agent_id": agent_id,
                "session_id": session_id,
            }
            # Basic validation
            if not note["asset_id"]:
                logger.warning(f"Note missing asset_id from agent {agent_id}, skipping")
                continue
            if note["severity"] not in ("info", "low", "medium", "high", "critical"):
                note["severity"] = "info"
            notes.append(note)

        # Parse <soc:summary_update_requested level="..." section="..." />
        for match in self.SUMMARY_UPDATE_PATTERN.finditer(response_text):
            attr_string = match.group(1)
            attrs = self._parse_attrs(attr_string)

            try:
                level = int(attrs.get("level", "2"))
            except ValueError:
                level = 2

            req = {
                "level": level,
                "section_id": attrs.get("section", attrs.get("section_id", "global")),
                "agent_id": agent_id,
            }
            summary_update_requests.append(req)

        # Parse <soc:action type="..." asset_id="..." detail="..." />
        for match in self.ACTION_PATTERN.finditer(response_text):
            attr_string = match.group(1)
            attrs = self._parse_attrs(attr_string)

            action = {
                "action_type": attrs.get("type", "unknown"),
                "asset_id": attrs.get("asset_id", None),
                "details": attrs.get("detail", attrs.get("details", "")),
                "agent_id": agent_id,
                "session_id": session_id,
            }
            actions.append(action)

        # Parse <soc:dispatch target="l2-linux-servers" task="..." />
        # L3 → L2 only.  L2 → L1 only.  L1 cannot dispatch.
        dispatches = []
        for match in self.DISPATCH_PATTERN.finditer(response_text):
            attrs = self._parse_attrs(match.group(1))
            target = attrs.get("target", "")
            task = attrs.get("task", "")
            if target and task:
                dispatches.append({
                    "target_agent_id": target,
                    "task": task,
                    "from_agent_id": agent_id,
                })

        result = {
            "notes": notes,
            "summary_update_requests": summary_update_requests,
            "actions": actions,
            "dispatches": dispatches,
        }

        if notes or summary_update_requests or actions or dispatches:
            logger.debug(
                f"Parsed from {agent_id}: {len(notes)} notes, "
                f"{len(summary_update_requests)} summary requests, "
                f"{len(actions)} actions, {len(dispatches)} dispatches"
            )

        return result
