#!/usr/bin/env bash
# Print the current public URL of the Forge Chat quick tunnel (latest one in the journal
# since the service last started).
journalctl --user -u forge-chat-tunnel --no-pager -o cat 2>/dev/null \
  | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -1
