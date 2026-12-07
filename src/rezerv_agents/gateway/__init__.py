"""LLM gateway (BUILD_SPEC.md section 11): per-job tokens, kill switch, budgets, usage accounting.

Workers never hold the Claude API key. Their Claude CLI points at this gateway (``ANTHROPIC_BASE_URL``) with a
short-lived token in place of the key; the gateway checks it, checks the kill switch and budgets, forwards the
call with the real key and records the usage and cost of every call in ``llm_calls``.
"""
