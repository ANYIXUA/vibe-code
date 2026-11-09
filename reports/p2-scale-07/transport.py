"""Serial, pinned and durably journaled Beijing model transport for Scale-07."""
import asyncio
from contextlib import nullcontext
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError, URLError

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT), str(HERE.parent / "p2-scale-04"), str(HERE.parent / "p2-scale-06")]

import run_bailian as prior
from app.services.model_errors import ModelGatewayError
from app.services.model_governance import known_usage

REQUEST_TIMEOUT = 40
CASE_TIMEOUT = 90
UNKNOWN_MARGIN_CNY = 0.5


def checkpoint(path, data):
    """Publish only complete JSON. A surviving .tmp remains incomplete evidence."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    if path.exists():
        raise FileExistsError(path)
    with temporary.open("x", encoding="utf-8", newline="\n") as output:
        json.dump(data, output, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    os.rename(temporary, path)


class Gateway(prior.RecordedGateway):
    case_deadline = None

    async def _exchange(self, body, record):
        # Direct HTTPS to the fixed Beijing host. No redirects, proxies or retries.
        async with httpx.AsyncClient(timeout=None, trust_env=False, follow_redirects=False) as client:
            async with client.stream(
                "POST", prior.ENDPOINT, content=body,
                headers={"Authorization": f"Bearer {self.settings.active_model_api_key}",
                         "Content-Type": "application/json", "Accept": "application/json"},
            ) as response:
                record["status"] = response.status_code
                record["response_headers"] = {k: v for k, v in response.headers.items()
                    if k in {"x-request-id", "x-dashscope-request-id", "request-id", "retry-after", "date"}}
                headers = record["response_headers"]
                record["request_id"] = (headers.get("x-request-id") or headers.get("x-dashscope-request-id")
                                        or headers.get("request-id"))
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > prior.MAX_BYTES:
                        raise ValueError("response_size_limit")
                    data.extend(chunk)
                return bytes(data)

    def _open_request(self, request, *, timeout):
        if request.full_url != prior.ENDPOINT or request.get_method() != "POST":
            raise ModelGatewayError("Evaluation rejected an unpinned endpoint.", code="eval_network_guard")
        # UTF-8 bytes exceed ordinary tokenizer counts. Add envelope / message / schema overhead.
        payload = json.loads(request.data)
        overhead = 256 + 32 * (len(payload.get("messages", ())) + len(payload.get("tools", ())))
        reserved = prior.estimate_cost(len(request.data) + overhead, prior.MAX_OUTPUT)
        if self.charged_estimate + reserved + UNKNOWN_MARGIN_CNY > self.cap:
            raise ModelGatewayError("Experiment cost guard reached.", code="eval_cost_cap")

        self.attempt += 1
        number = len(self.records) + 1
        name = f"exchange-{number:05}.json"
        started = time.monotonic()
        model_deadline = started + min(timeout, REQUEST_TIMEOUT)
        case_limited = self.case_deadline is not None and self.case_deadline <= model_deadline
        deadline = self.case_deadline if case_limited else model_deadline
        record = {"case_id": self.case_id, "exchange": number, "logical_call": self.logical_call,
                  "attempt": self.attempt, "started_at_utc": prior.now(), "endpoint": prior.ENDPOINT,
                  "request_sha256": sha256(request.data).hexdigest(),
                  "request_body_utf8": request.data.decode("utf-8"), "request": payload,
                  "deadline_kind": "case_timeout" if case_limited else "request_timeout",
                  "wall_limit_seconds": max(0.0, deadline - started), "reserved_cny": reserved,
                  "response_complete": False}
        checkpoint(self.directory / "http-starts" / name, self.clean(record))
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            # Use a dedicated loop so cleanup does not wait on a cancelled DNS worker.
            with self.network.provider() if self.network is not None else nullcontext():
                loop = asyncio.new_event_loop()
                try:
                    data = loop.run_until_complete(asyncio.wait_for(self._exchange(request.data, record), remaining))
                finally:
                    loop.close()
            record["response_complete"] = True
            record["response_sha256"] = sha256(data).hexdigest()
            record["response_body_utf8"] = data.decode("utf-8")
            decoded = json.loads(data)
            if not isinstance(decoded, dict):
                raise ValueError("response_not_object")
            record["response"] = decoded
            record["request_id"] = record.get("request_id") or decoded.get("request_id") or decoded.get("id")
            record["returned_model"] = decoded.get("model")
            record["usage"] = decoded.get("usage")
            if record.get("status") != 200:
                raise HTTPError(prior.ENDPOINT, record["status"], "model HTTP error", None, None)
            return io.BytesIO(data)
        except TimeoutError:
            record["failure"] = record["deadline_kind"]
            raise URLError(record["failure"]) from None
        except HTTPError:
            record["failure"] = f"http_{record['status']}"
            raise
        except (httpx.HTTPError, OSError) as exc:
            record["failure"] = type(exc).__name__
            raise URLError(record["failure"]) from None
        except (ValueError, UnicodeError):
            record["failure"] = "invalid_response"
            raise
        finally:
            record["finished_at_utc"] = prior.now()
            record["latency_ms"] = round((time.monotonic() - started) * 1000, 3)
            usage = known_usage(record.get("response"), "chat")
            record["known_usage"] = usage
            charge = prior.estimate_cost(*usage) if usage else reserved
            record["guard_charge_cny"] = charge
            self.charged_estimate += charge
            safe = self.clean(record)
            checkpoint(self.directory / "http" / name, safe)
            self.records.append(safe)
