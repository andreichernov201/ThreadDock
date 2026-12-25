"""Shared durable approval state key; no archive or storage imports."""


def approval_key(owner_id: int) -> str:
    return f"private-vault-scope-v1:{owner_id}"
