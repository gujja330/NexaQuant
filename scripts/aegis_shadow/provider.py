"""Process-local circuit breaker for private market-data workers."""
from dataclasses import dataclass, field
import json
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlsplit

from scripts.aegis_local_state import contained
from scripts.aegis_shadow.pipeline import _json


class ProviderCircuitOpen(OSError):
    pass


def policy(root, market):
    path = contained(root, Path(".aegis-local/unified/inputs") / market / "provider_policy.json")
    default = {"market": market, "attempts": 1, "timeout_seconds": 15, "failure_threshold": 3,
               "cooldown_seconds": 60, "backoff_seconds": 1}
    data = _json(path) if path.is_file() else default
    bounds = {"attempts": (1, 3), "timeout_seconds": (1, 120), "failure_threshold": (1, 20),
              "cooldown_seconds": (1, 600), "backoff_seconds": (0, 30)}
    if (not isinstance(data, dict) or set(data) != set(default) or data["market"] != market or
            any(type(data[key]) is not int or not low <= data[key] <= high for key, (low, high) in bounds.items())):
        raise ValueError("invalid private price provider policy")
    return data


def failure_category(error):
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", getattr(error, "code", None))
    if type(error).__name__ == "YFRateLimitError" or status == 429:
        return "RATE_LIMITED"
    if isinstance(error, TimeoutError) or type(error).__name__ in {"Timeout", "ConnectTimeout", "ReadTimeout"}:
        return "NETWORK_TIMEOUT"
    if isinstance(error, ConnectionError) or type(error).__name__ == "ConnectionError" or (isinstance(status, int) and 500 <= status <= 599):
        return "TEMPORARY_PROVIDER_FAILURE"
    reason = getattr(error, "reason", None)
    if isinstance(reason, OSError):
        return failure_category(reason) or "TEMPORARY_PROVIDER_FAILURE"
    return None


@dataclass
class PriceCircuit:
    config: dict
    clock: object = monotonic
    pause: object = sleep
    consecutive: int = 0
    reopen_at: float = 0
    counts: dict = field(default_factory=dict)
    lock: object = field(default_factory=Lock, repr=False, compare=False)

    def require_open_route(self):
        with self.lock:
            if self.clock() < self.reopen_at:
                self.counts["CIRCUIT_OPEN"] = self.counts.get("CIRCUIT_OPEN", 0) + 1
                raise ProviderCircuitOpen("private provider circuit is cooling down")

    def call(self, method, *args, **kwargs):
        limit = self.config["timeout_seconds"]
        requested = kwargs.get("timeout")
        kwargs["timeout"] = (tuple(min(value or limit, limit) for value in requested) if isinstance(requested, tuple)
                             else min(requested or limit, limit))
        for number in range(1, self.config["attempts"] + 1):
            self.require_open_route()
            try:
                result = method(*args, **kwargs)
            except Exception as error:
                category = failure_category(error)
                if category is None:
                    raise
                with self.lock:
                    self.counts[category] = self.counts.get(category, 0) + 1
                    self.consecutive += 1
                    tripped = category == "RATE_LIMITED" or self.consecutive >= self.config["failure_threshold"]
                    if tripped:
                        self.reopen_at = self.clock() + self.config["cooldown_seconds"]
                if tripped:
                    raise
                if number == self.config["attempts"]:
                    raise
                self.pause(number * self.config["backoff_seconds"])
            else:
                with self.lock:
                    if getattr(result, "empty", False):
                        self.counts["EMPTY_RESPONSE"] = self.counts.get("EMPTY_RESPONSE", 0) + 1
                    else:
                        self.consecutive = 0
                return result


def install(config):
    import yfinance as yf

    circuit = PriceCircuit(config)
    download = yf.download
    history = yf.Ticker.history
    # Both adapters use blocking calls. Disable parallel yfinance download
    # workers so they cannot race the process-local circuit state.
    def bounded_download(*args, **kwargs):
        kwargs["threads"] = False
        circuit.require_open_route()
        kwargs["timeout"] = min(kwargs.get("timeout") or config["timeout_seconds"], config["timeout_seconds"])
        # Batch download delegates per-symbol history to the wrapped method.
        # Counting the enclosing batch again masks consecutive symbol failures.
        return download(*args, **kwargs)

    def bounded_history(ticker, *args, **kwargs):
        return circuit.call(history, ticker, *args, **kwargs)

    yf.download = bounded_download
    yf.Ticker.history = bounded_history
    return circuit


def install_http(config):
    """Bound public idempotent HTTP reads in private ingestion workers."""
    from urllib import error as urlerror, request as urllib

    import requests

    circuits = {}
    original_request, original_open = requests.Session.request, urllib.urlopen

    def circuit(url):
        hostname = urlsplit(url).hostname
        if not hostname:
            return None
        return circuits.setdefault(hostname, PriceCircuit(config))

    def request(session, method, url, *args, **kwargs):
        gate = circuit(url) if method.upper() == "GET" and not kwargs.get("stream") else None
        if gate is None:
            return original_request(session, method, url, *args, **kwargs)

        def send(*inner_args, **inner_kwargs):
            response = original_request(session, method, url, *inner_args, **inner_kwargs)
            if response.status_code == 429 or 500 <= response.status_code <= 599:
                raise requests.HTTPError("transient provider response", response=response)
            return response

        try:
            return gate.call(send, *args, **kwargs)
        except ProviderCircuitOpen as error:
            raise requests.ConnectionError(str(error)) from error
        except requests.HTTPError as error:
            if error.response is not None:
                return error.response
            raise

    def urlopen(url, data=None, timeout=None, *args, **kwargs):
        address = url.full_url if isinstance(url, urllib.Request) else url
        method = url.get_method() if isinstance(url, urllib.Request) else "GET"
        gate = circuit(address) if method == "GET" and data is None else None
        if gate is None or args:
            if timeout is None:
                return original_open(url, data, *args, **kwargs)
            return original_open(url, data, timeout, *args, **kwargs)
        try:
            return gate.call(original_open, url, data, timeout=timeout, **kwargs)
        except ProviderCircuitOpen as error:
            raise urlerror.URLError(str(error)) from error

    requests.Session.request = request
    urllib.urlopen = urlopen
    return circuits
