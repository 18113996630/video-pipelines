import secrets
import time


def new_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000):013x}{secrets.token_hex(4)}"


def new_trace_id() -> str:
    return new_id("trace")
