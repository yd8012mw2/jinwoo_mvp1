"""Prompt builder for SOC agent prompts at each level."""

import json
import logging
from typing import Optional

import aiosqlite

logger = logging.getLogger(__name__)

MAX_SECTION_CHARS = 4000


def _truncate(text: str, max_chars: int = MAX_SECTION_CHARS) -> str:
    if len(text) > max_chars:
        return text[:max_chars] + "\n... [truncated]"
    return text


class PromptBuilder:
    """Builds structured prompts for L1, L2, L3, and Summarization agents."""

    # ── L1: Asset-level analyst ────────────────────────────────────────────────

    async def build_l1_prompt(
        self,
        db: aiosqlite.Connection,
        asset_id: str,
        task_description: str,
    ) -> str:
        # Asset info
        async with db.execute(
            "SELECT * FROM assets WHERE id = ?", (asset_id,)
        ) as cur:
            asset_row = await cur.fetchone()
        asset = dict(asset_row) if asset_row else {}

        # Preserved prompt for asset
        async with db.execute(
            "SELECT content FROM preserved_prompts WHERE scope_id = ?", (asset_id,)
        ) as cur:
            pp_row = await cur.fetchone()
        preserved = pp_row["content"] if pp_row else ""

        # Latest L3 global summary
        async with db.execute(
            "SELECT content FROM summaries WHERE level = 3 AND scope_id = 'global' ORDER BY created_at DESC LIMIT 1"
        ) as cur:
            l3_row = await cur.fetchone()
        l3_summary = l3_row["content"] if l3_row else "(none)"

        # Latest L2 section summary
        section_id = asset.get("section_id", "")
        async with db.execute(
            "SELECT content FROM summaries WHERE level = 2 AND scope_id = ? ORDER BY created_at DESC LIMIT 1",
            (section_id,),
        ) as cur:
            l2_row = await cur.fetchone()
        l2_summary = l2_row["content"] if l2_row else "(none)"

        # Recent L1 notes for this asset
        async with db.execute(
            "SELECT created_at, severity, content FROM notes WHERE asset_id = ? ORDER BY created_at DESC LIMIT 20",
            (asset_id,),
        ) as cur:
            notes_rows = await cur.fetchall()
        notes_text = "\n".join(
            f"[{r['created_at']}] [{r['severity'].upper()}] {r['content']}"
            for r in notes_rows
        ) or "(no previous notes)"

        # SSH credential info for this asset
        import os as _os
        ssh_key_path = _os.environ.get("SOC_AGENT_SSH_KEY", "/root/.ssh/soc_agent_key")
        ip = asset.get("ip_address", "")
        ssh_section = ""
        if ip:
            ssh_section = f"""
## SSH Access
You have SSH access to this asset. Use the bash tool to run commands via SSH:
  ssh -i {ssh_key_path} -o StrictHostKeyChecking=no -o ConnectTimeout=10 soc_agent@{ip} '<command>'

IMPORTANT: Before calling any tool that modifies system state or executes shell commands,
you MUST first state in plain text what you are about to do and why.
"""

        prompt = f"""[SYSTEM CONTEXT]
You are a Level 1 SOC agent responsible for asset: {asset.get('name', asset_id)} ({ip}).
Asset type: {asset.get('asset_type', 'N/A')}  |  Section: {section_id}

⚠️ MANDATORY RULE — ALWAYS FOLLOW:
Before calling ANY bash or write tool, you MUST output a plain-text sentence explaining:
  1) What command you are about to run
  2) Why you need to run it (what security question it answers)

Example: "I am going to run 'ps aux' via SSH to check for unauthorized processes running on the asset."

Do NOT skip this step. The operator reads your explanation to decide whether to approve the action.
This explanation must appear as plain text BEFORE the tool call, not after.
{ssh_section}
[PRESERVED CONTEXT — Asset-specific notes from operator]
{_truncate(preserved) if preserved else "(none)"}

[GLOBAL SUMMARY — Level 3]
{_truncate(l3_summary)}

[SECTION SUMMARY — Level 2]
{_truncate(l2_summary)}

[YOUR ASSET NOTES — Level 1]
{_truncate(notes_text)}

[TASK]
{task_description}

When you have findings, output them using these XML tags:
<soc:note asset_id="{asset_id}" severity="info|low|medium|high|critical">
  Finding description here.
</soc:note>
<soc:summary_update_requested level="2" section="{section_id}" />
<soc:action type="action_type" asset_id="{asset_id}" pid="123" reason="explanation" />
"""
        return prompt

    # ── L2: Section-level supervisor ───────────────────────────────────────────

    async def build_l2_prompt(
        self,
        db: aiosqlite.Connection,
        section_id: str,
        task_description: str,
    ) -> str:
        # Section info
        async with db.execute(
            "SELECT * FROM sections WHERE id = ?", (section_id,)
        ) as cur:
            section_row = await cur.fetchone()
        section = dict(section_row) if section_row else {}

        # Preserved prompt for section
        async with db.execute(
            "SELECT content FROM preserved_prompts WHERE scope_id = ?", (section_id,)
        ) as cur:
            pp_row = await cur.fetchone()
        preserved = pp_row["content"] if pp_row else ""

        # L3 global summary
        async with db.execute(
            "SELECT content FROM summaries WHERE level = 3 AND scope_id = 'global' ORDER BY created_at DESC LIMIT 1"
        ) as cur:
            l3_row = await cur.fetchone()
        l3_summary = l3_row["content"] if l3_row else "(none)"

        # Current L2 summary
        async with db.execute(
            "SELECT content FROM summaries WHERE level = 2 AND scope_id = ? ORDER BY created_at DESC LIMIT 1",
            (section_id,),
        ) as cur:
            l2_row = await cur.fetchone()
        l2_summary = l2_row["content"] if l2_row else "(none)"

        # Assets in section
        async with db.execute(
            "SELECT id, name FROM assets WHERE section_id = ? AND enabled = 1", (section_id,)
        ) as cur:
            assets = await cur.fetchall()

        # Aggregated L1 notes for all section assets
        asset_ids = [a["id"] for a in assets]
        notes_parts = []
        for aid in asset_ids:
            async with db.execute(
                "SELECT created_at, severity, content FROM notes WHERE asset_id = ? ORDER BY created_at DESC LIMIT 10",
                (aid,),
            ) as cur:
                rows = await cur.fetchall()
            if rows:
                notes_parts.append(f"### Asset: {aid}")
                notes_parts.extend(
                    f"  [{r['created_at']}] [{r['severity'].upper()}] {r['content']}"
                    for r in rows
                )
        aggregated_notes = "\n".join(notes_parts) or "(no recent notes)"

        assets_list = "\n".join(f"- {a['id']}: {a['name']}" for a in assets) or "(none)"

        prompt = f"""[SYSTEM CONTEXT]
You are a Level 2 SOC Supervisor agent for section: {section.get('name', section_id)} ({section_id})
Assets in your section: {assets_list}

⛔ CRITICAL CONSTRAINTS — NEVER VIOLATE:
1. You CANNOT run bash, SSH, or any shell commands. You have no direct access to assets.
2. You MUST delegate asset-level actions to L1 agents using <soc:dispatch>.
3. For tasks that need to run on ALL assets in your section, write one <soc:dispatch> per asset.
4. L1 agents will execute the actual commands on each asset.
5. ALL data you need is already provided below in this prompt. Do NOT call any MCP tools
   (soc-db_*, soc_read_*, etc.). Calling MCP tools will produce no output — work only with
   the data already in this prompt.

When you receive a task from L3 (or from an operator), you MUST:
  a) Decide which assets in your section are relevant.
  b) Write one <soc:dispatch> per relevant L1 agent with a specific, actionable task.

Important: Before calling any tool that writes files, modifies system state, or
executes shell commands, you MUST first state in plain text what you are about to do and why.

[PRESERVED CONTEXT — Section-specific notes from operator]
{_truncate(preserved) if preserved else "(none)"}

[GLOBAL SUMMARY — Level 3]
{_truncate(l3_summary)}

[YOUR SECTION SUMMARY — Level 2 (current)]
{_truncate(l2_summary)}

[LEVEL 1 NOTES — All assets in your section]
{_truncate(aggregated_notes)}

[TASK]
{task_description}

## Output XML Tags
- Section note: <soc:note asset_id="ASSET_ID" severity="info|low|medium|high|critical">content</soc:note>
- Summary update: <soc:summary_update_requested level="2" section="{section_id}" />
- Audit action: <soc:action type="analyze|escalate" asset_id="ASSET_ID" detail="description" />
- Delegate to L1: <soc:dispatch target="l1-ASSET-ID" task="Exact task for the asset agent." />

IMPORTANT — CALLBACK HANDLING:
If your task starts with "[CALLBACK from", it means an L1 agent completed a task you dispatched.
Read the result carefully and:
1. Write a concise section-level summary of all results received.
2. Write a <soc:note> for each asset with key findings.
3. Request a section summary update: <soc:summary_update_requested level="2" section="{section_id}" />
4. Do NOT re-dispatch the same task unless the result shows failure requiring retry.

Synthesize section-level security posture. Escalate significant findings to L3.
"""
        return prompt

    # ── L3: Global director ────────────────────────────────────────────────────

    async def build_l3_prompt(
        self,
        db: aiosqlite.Connection,
        task_description: str,
        operator_messages: Optional[list[dict]] = None,
    ) -> str:
        # All sections
        async with db.execute("SELECT id, name, description FROM sections") as cur:
            sections = [dict(r) for r in await cur.fetchall()]

        # Preserved prompt for global
        async with db.execute(
            "SELECT content FROM preserved_prompts WHERE scope_id = 'global'"
        ) as cur:
            pp_row = await cur.fetchone()
        preserved = pp_row["content"] if pp_row else ""

        # Current L3 summary
        async with db.execute(
            "SELECT content FROM summaries WHERE level = 3 AND scope_id = 'global' ORDER BY created_at DESC LIMIT 1"
        ) as cur:
            l3_row = await cur.fetchone()
        l3_summary = l3_row["content"] if l3_row else "(none)"

        # All L2 summaries
        l2_parts = []
        for section in sections:
            async with db.execute(
                "SELECT content FROM summaries WHERE level = 2 AND scope_id = ? ORDER BY created_at DESC LIMIT 1",
                (section["id"],),
            ) as cur:
                l2_row = await cur.fetchone()
            l2_content = l2_row["content"] if l2_row else "(no summary)"
            l2_parts.append(f"### Section: {section['name']} ({section['id']})\n{_truncate(l2_content, 1000)}")
        l2_summaries = "\n\n".join(l2_parts) or "(no section summaries)"

        # Pending operator messages
        op_messages_text = ""
        if operator_messages:
            op_lines = []
            for msg in operator_messages:
                op_lines.append(f"[{msg.get('created_at', '')}] Operator: {msg.get('message', '')}")
            op_messages_text = "\n".join(op_lines)

        sections_list = "\n".join(f"- {s['id']}: {s['name']} — {s.get('description', '')}" for s in sections)

        prompt = f"""[SYSTEM CONTEXT]
You are the Level 3 Global SOC Director agent.
Monitored sections: {sections_list if sections_list else "(none)"}

⛔ CRITICAL CONSTRAINTS — NEVER VIOLATE:
1. You CANNOT run bash, SSH, or any shell commands. You have no direct access to assets.
2. You CANNOT dispatch tasks directly to L1 agents.
3. You MUST delegate asset-level actions to L2 section agents using <soc:dispatch>.
4. L2 agents will in turn instruct L1 agents to execute on individual assets.
5. ALL data you need is already provided below in this prompt. Do NOT call any MCP tools
   (soc-db_*, soc_read_*, etc.). Calling MCP tools will produce no output — work only with
   the data already in this prompt.

When an operator asks you to perform an action on assets (e.g., block an IP, install a package,
run a scan), you MUST:
  a) Decide which sections are affected.
  b) Write one <soc:dispatch> per relevant L2 section agent with a clear task description.
  c) The L2 agent will coordinate the actual execution across its assets.

[PRESERVED CONTEXT — Global notes from operator]
{_truncate(preserved) if preserved else "(none)"}

[GLOBAL SUMMARY — Level 3 (current)]
{_truncate(l3_summary)}

[LEVEL 2 SECTION SUMMARIES — All sections]
{_truncate(l2_summaries)}

[OPERATOR MESSAGES — Direct from Web App]
{op_messages_text if op_messages_text else "(none)"}

[TASK]
{task_description}

## Output XML Tags
- Global note: <soc:note asset_id="global" severity="info|medium|high|critical">content</soc:note>
- Summary update: <soc:summary_update_requested level="3" section="global" />
- Audit action: <soc:action type="directive|alert" asset_id="global" detail="description" />
- Delegate to L2: <soc:dispatch target="l2-SECTION-ID" task="Exact task for the section agent to carry out." />

Example dispatch when operator says "block IP X on all assets":
<soc:dispatch target="l2-linux-servers" task="Block IP 192.168.1.200 on all Linux servers in this section. SSH into each asset and run: iptables -A INPUT -s 192.168.1.200 -j DROP && iptables -A OUTPUT -d 192.168.1.200 -j DROP" />

IMPORTANT — CALLBACK HANDLING:
If your task starts with "[CALLBACK from", it means a lower-level agent has completed work
you dispatched. Read the result carefully and:
1. Write a concise summary of what was accomplished (or what failed).
2. If the original question came from an operator, write a clear final answer as plain text.
3. Write a <soc:note asset_id="global"> with the outcome for audit purposes.
4. Do NOT dispatch again for the same task unless the result shows failure.
"""
        return prompt

    # ── Summarization agent ────────────────────────────────────────────────────

    async def build_summarization_prompt(
        self,
        overflowing_summary: str,
        recent_notes: Optional[list[dict]] = None,
    ) -> str:
        notes_text = ""
        if recent_notes:
            notes_text = "\n".join(
                f"[{n.get('created_at', '')}] [{n.get('severity', 'info').upper()}] {n.get('content', '')}"
                for n in recent_notes[:20]
            )

        prompt = f"""You are a SOC Archivist agent. Your role is to compact and summarize security intelligence.

## Overflowing Summary (needs compaction)
{_truncate(overflowing_summary, 3000)}

## Recent Notes (for additional context)
{_truncate(notes_text, 1000) if notes_text else "(none)"}

## Your Task
Create a concise, dense summary that:
1. Preserves all critical security findings, alerts, and action items
2. Retains key threat indicators (IPs, hashes, CVEs, patterns)
3. Removes redundant or superseded information
4. Maintains chronological context where important
5. Stays under 3500 characters

Output ONLY the compacted summary text with no XML tags or preamble.
"""
        return prompt
