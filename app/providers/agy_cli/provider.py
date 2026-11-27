from __future__ import annotations

import json
import math
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from app.core.errors import ProviderConfigError, ProviderError, ProviderOutputError, ProviderTimeoutError
from app.core.pricing import PricingTable
from app.core.redaction import redact_text
from app.providers.base import LLMResponse


class AgyCliLLMProvider:
    """agy CLI adapter: prompt via stdin (stream-json user event), structured output enforced by --json-schema.

    Verified invocation (2026-11-27): --print requires an argument; plain json output has no stdin path,
    so the stream-json input/output pair with --print '' is the supported stdin route.
    """

    provider_name = "agy_cli"
    impl_version = "1"

    def __init__(
        self,
        model: str,
        pricing: PricingTable,
        binary: str = "agy",
        timeout_s: float = 120.0,
    ) -> None:
        self.model = model
        self._pricing = pricing
        self._binary = binary
        self._timeout_s = timeout_s

    def complete(
        self, prompt: str, json_schema: dict[str, Any] | None = None, params: dict[str, Any] | None = None
    ) -> LLMResponse:
        schema_path: Path | None = None
        if json_schema is not None:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".json", prefix="vp_agy_schema_", delete=False, encoding="utf-8"
            ) as handle:
                json.dump(json_schema, handle, ensure_ascii=False)
                schema_path = Path(handle.name)
        argv = [self._binary, "--input-format", "stream-json", "--output-format", "stream-json"]
        if schema_path is not None:
            argv += ["--json-schema", str(schema_path)]
        argv += ["--model", self.model, "--print-timeout", f"{math.ceil(self._timeout_s)}s"]
        effort = (params or {}).get("effort")
        if effort:
            argv += ["--effort", str(effort)]
        argv += ["--print", ""]
        stdin_message = json.dumps(
            {"event": "user", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}},
            ensure_ascii=False,
        )
        try:
            completed = subprocess.run(
                argv,
                input=stdin_message + "\n",
                capture_output=True,
                text=True,
                timeout=self._timeout_s + 2.0,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ProviderTimeoutError(f"agy CLI exceeded {self._timeout_s}s") from exc
        except FileNotFoundError as exc:
            raise ProviderConfigError(f"agy binary not found: {self._binary}") from exc
        finally:
            if schema_path is not None:
                schema_path.unlink(missing_ok=True)
        envelope: dict[str, Any] | None = None
        init_model: str | None = None
        for line in completed.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("event") == "result":
                envelope = event.get("result")
            elif event.get("event") == "init":
                init_model = event.get("init", {}).get("model")
        if envelope is not None and envelope.get("status") != "SUCCESS":
            raise ProviderError(redact_text(str(envelope.get("error") or "agy call failed")))
        if completed.returncode != 0:
            raise ProviderError(redact_text(completed.stderr[-2000:] or f"agy exited {completed.returncode}"))
        if envelope is None:
            raise ProviderOutputError("agy produced no result event")
        parsed = envelope.get("structured_output")
        response_text = envelope.get("response") or ""
        if parsed is None:
            try:
                parsed = json.loads(response_text)
            except json.JSONDecodeError:
                if json_schema is not None:
                    raise ProviderOutputError("agy response is neither structured_output nor JSON text")
                parsed = None
        if parsed is not None and not isinstance(parsed, dict):
            raise ProviderOutputError("agy structured output is not a JSON object")
        usage = envelope.get("usage") or {}
        return LLMResponse(
            text=response_text,
            parsed=parsed,
            usage=usage,
            cost_cny=self._pricing.estimate_cost_cny(self.model, usage),
            model_version=init_model or self.model,
            raw=envelope,
            raw_ref=None,
        )
