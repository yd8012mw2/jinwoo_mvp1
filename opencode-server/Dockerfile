FROM ubuntu:24.04

RUN apt-get update && apt-get install -y \
    curl git openssh-client python3 python3-pip nodejs npm \
    && rm -rf /var/lib/apt/lists/*

# Install OpenCode
RUN curl -fsSL https://opencode.ai/install | bash
ENV PATH="/root/.opencode/bin:$PATH"

# Clone cybersecurity skills
RUN git clone https://github.com/mukul975/Anthropic-Cybersecurity-Skills.git \
    /app/skills/cybersecurity

# Install SOC MCP server dependencies
COPY soc-mcp/ /app/soc-mcp/
RUN pip3 install --break-system-packages -r /app/soc-mcp/requirements.txt

# Pre-install skills-mcp so it doesn't need to download at runtime
RUN npm install -g skills-mcp 2>/dev/null || true

# OpenCode configuration
COPY opencode.json /app/opencode.json
COPY patch_models.py /app/patch_models.py
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

WORKDIR /app

EXPOSE 4096

ENTRYPOINT ["/app/entrypoint.sh"]
