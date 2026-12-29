"""Phase 7 mail: read-only Gmail monitoring (confirmations, OA, interviews), notifications and daily reports.

Everything is disabled by default (config ``mail.enabled: false``, ``mail.send_enabled: false``). Reading and
sending use separate OAuth tokens with minimal scopes (gmail.readonly / gmail.send). Email bodies are untrusted
data: nothing in them is followed, clicked or answered. Notifications go only to the user's own address.
"""
