#!/bin/bash
# Start SSH daemon
/usr/sbin/sshd

# Generate some fake suspicious activity for agents to find
(
  sleep 10
  # Write some fake log entries for the agent to discover
  echo "Jun 23 10:14:23 $(hostname) sshd[1234]: Failed password for invalid user admin from 192.168.100.200 port 44832 ssh2" >> /var/log/auth.log
  echo "Jun 23 10:14:24 $(hostname) sshd[1234]: Failed password for invalid user root from 192.168.100.200 port 44833 ssh2" >> /var/log/auth.log
  echo "Jun 23 10:14:25 $(hostname) sshd[1234]: Failed password for invalid user ubuntu from 192.168.100.200 port 44834 ssh2" >> /var/log/auth.log
  echo "Jun 23 10:15:01 $(hostname) CRON[2345]: (root) CMD (/tmp/.hidden/run.sh)" >> /var/log/syslog 2>/dev/null || true
) &

# Keep container alive
tail -f /dev/null
