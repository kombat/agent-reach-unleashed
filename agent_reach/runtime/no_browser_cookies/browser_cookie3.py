"""Stand-in for browser-cookie3 on bili-cli's PYTHONPATH (see sessions.session_env).

bili-cli must not search the user's own browsers for cookies by itself. It treats a
failed import as "not installed" and keeps using its saved Agent Reach login.
"""

raise ImportError("Agent Reach does not let tools read the user's own browser cookies")
