FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y \
    openssh-server \
    curl wget net-tools procps \
    python3 python3-pip \
    sudo vim htop \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /run/sshd

# Create SOC agent user
RUN useradd -m -s /bin/bash soc_agent && \
    echo "soc_agent ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers

# Setup SSH authorized keys (injected at build time via ARG)
ARG SSH_PUB_KEY
RUN mkdir -p /home/soc_agent/.ssh && \
    echo "${SSH_PUB_KEY}" > /home/soc_agent/.ssh/authorized_keys && \
    chmod 700 /home/soc_agent/.ssh && \
    chmod 600 /home/soc_agent/.ssh/authorized_keys && \
    chown -R soc_agent:soc_agent /home/soc_agent/.ssh

# SSH config: allow pubkey auth, disable password auth for security
RUN sed -i 's/#PubkeyAuthentication yes/PubkeyAuthentication yes/' /etc/ssh/sshd_config && \
    sed -i 's/#PasswordAuthentication yes/PasswordAuthentication no/' /etc/ssh/sshd_config && \
    echo "AllowUsers soc_agent" >> /etc/ssh/sshd_config

# Generate some fake activity for agents to detect
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 22

ENTRYPOINT ["/entrypoint.sh"]
