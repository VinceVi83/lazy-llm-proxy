"""Client authentication, per-client request filtering and request logging for llm_proxy."""

import importlib.util
import ipaddress
import json
import logging
import time
from pathlib import Path
from typing import Any

import yaml
from fastapi import Request

from common.conf_manager import cfg

CFG_FILTER_TEMPLATE = '''"""Request filter for client "{name}": modify the body or raise RejectRequest (403), loaded once at startup."""

from router_filter import RejectRequest


def handle(endpoint: str, body: dict) -> dict:
    # body.pop("user", None)  |  body["temperature"] = 0.5  |  raise RejectRequest("content not allowed")
    return body
'''

# Sampling noise hidden from the logs when no explicit field list is configured.
DEFAULT_HIDE_FIELDS = ["temperature", "top_p", "top_k", "seed", "n",
                       "frequency_penalty", "presence_penalty", "logprobs", "top_logprobs"]


class RejectRequest(Exception):
    """Raised by a filter to refuse a request (HTTP 403)."""


class AuthError(Exception):
    """Raised when the API key is missing or invalid (HTTP 401)."""


class Client:
    """A configured client: name, API key, displayed log keys, ignored keys, filter handler and log file."""

    def __init__(self, name: str, api_key: str, log_keys: list[str], handler: Any,
                 hide_keys: list[str] | None = None):
        self.name = name
        self.api_key = api_key
        self.log_keys = log_keys
        self.hide_keys = hide_keys or []
        self.handler = handler
        self.logger: logging.Logger | None = None


def _field_lines(key: str, value: Any, indent: str) -> list[str]:
    """Render one request field readably: 'messages' as '[role] content' lines, anything else as JSON."""
    if key == "messages" and isinstance(value, list) and value and all(isinstance(m, dict) for m in value):
        lines = [f"{indent}{key}:"]
        for message in value:
            content = message.get("content", "")
            if isinstance(content, str):
                text = content.replace("\r\n", "\n").replace("\n", f"\n{indent}    ")
                lines.append(f"{indent}  [{message.get('role', '?')}] {text}")
            else:
                lines.append(f"{indent}  " + json.dumps(message, ensure_ascii=False))
        return lines
    return [f"{indent}{key}: " + json.dumps(value, ensure_ascii=False)]


class RouterFilter:
    """Loads the YAML and the filters at startup, then authenticates, filters and logs."""

    def __init__(self, config_path: str):
        router_cfg = self._read_yaml(config_path)
        items = router_cfg.get("trusted_ips") or []
        if not isinstance(items, list):
            raise SystemExit("[router_filter] 'trusted_ips' must be a list")
        self.trusted = self._parse_trusted(items)
        raw_hide = router_cfg.get("hide_fields")
        self.hide_fields = [str(k) for k in raw_hide] if isinstance(raw_hide, list) else list(DEFAULT_HIDE_FIELDS)
        # Fixed request-log location (no YAML key): one file per machine in the shared conf dir.
        self.logs_dir = cfg.config_dir / "requests"
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SystemExit(f"[router_filter] cannot create request logs dir '{self.logs_dir}': {exc}")
        filters_dir = router_cfg.get("filters_dir")
        if filters_dir is None:
            self.filters_dir = cfg.project_dir / "filters"
        elif not isinstance(filters_dir, str) or not filters_dir:
            raise SystemExit("[router_filter] 'filters_dir' must be a non-empty string")
        else:
            self.filters_dir = Path(filters_dir)
        try:
            self.filters_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SystemExit(f"[router_filter] cannot create filters_dir '{self.filters_dir}': {exc}")
        # Bypass traffic (trusted IP, unknown key) has no machine name: one global log.
        self.main_logger = self._build_logger("main", cfg.config_dir / "requests.log")
        clients = router_cfg.get("clients") or {}
        if not isinstance(clients, dict):
            raise SystemExit("[router_filter] 'clients' must be a mapping")
        self.by_key: dict[str, Client] = {}
        self._load_clients(clients)

    @staticmethod
    def _read_yaml(path: str) -> dict:
        try:
            with open(path, encoding="utf-8") as fh:
                cfg = yaml.safe_load(fh)
        except (OSError, yaml.YAMLError) as exc:
            raise SystemExit(f"[router_filter] cannot read YAML '{path}': {exc}")
        if not isinstance(cfg, dict):
            raise SystemExit("[router_filter] YAML must be a mapping")
        return cfg

    @staticmethod
    def _parse_trusted(items: list[str]) -> list:
        try:
            return [ipaddress.ip_network(i, strict=False) for i in items]
        except ValueError as exc:
            raise SystemExit(f"[router_filter] invalid trusted_ips entry: {exc}")

    @staticmethod
    def _build_logger(name: str, path) -> logging.Logger:
        logger = logging.getLogger(f"router_filter.{name}")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        for old in list(logger.handlers):
            logger.removeHandler(old)
            old.close()
        try:
            handler = logging.FileHandler(path, encoding="utf-8")
        except (OSError, TypeError) as exc:
            raise SystemExit(f"[router_filter] cannot open request log '{path}': {exc}")
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        return logger

    def _load_clients(self, clients: dict) -> None:
        for name, entry in clients.items():
            if not isinstance(entry, dict) or not entry.get("api_key"):
                raise SystemExit(f"[router_filter] client '{name}': 'api_key' is required")
            key = entry["api_key"]
            if key in self.by_key:
                raise SystemExit(f"[router_filter] client '{name}': duplicate api_key")
            log_keys = entry.get("log_fields") or entry.get("filter") or []
            if not isinstance(log_keys, list):
                raise SystemExit(f"[router_filter] client '{name}': 'log_fields' (or legacy 'filter') must be a list")
            hide_keys = entry.get("hide_fields") or []
            if not isinstance(hide_keys, list):
                raise SystemExit(f"[router_filter] client '{name}': 'hide_fields' must be a list")
            path = self.filters_dir / f"{name}_filter.py"
            if not path.exists():
                path.write_text(CFG_FILTER_TEMPLATE.format(name=name), encoding="utf-8")
            handler = self._import_filter(name, path)
            client = Client(name, key, [str(k) for k in log_keys], handler, [str(k) for k in hide_keys])
            client.logger = self._build_logger(name, self.logs_dir / f"{name}.log")
            self.by_key[key] = client

    @staticmethod
    def _import_filter(name: str, path: Path) -> Any:
        try:
            spec = importlib.util.spec_from_file_location(f"{name}_filter", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as exc:
            raise SystemExit(f"[router_filter] cannot load filter '{path}': {exc}")
        if not callable(getattr(module, "handle", None)):
            raise SystemExit(f"[router_filter] filter '{path}' has no handle(endpoint, body)")
        return module.handle

    def _is_trusted(self, ip: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(addr in net for net in self.trusted)

    @staticmethod
    def _extract_key(request: Request) -> str:
        auth = request.headers.get("authorization", "")
        return auth[7:].strip() if auth.lower().startswith("bearer ") else ""

    def authenticate(self, request: Request) -> Client | None:
        ip = request.client.host if request.client else ""
        trusted = self._is_trusted(ip)
        client = self.by_key.get(self._extract_key(request))
        if client is not None:
            return client  # an explicit known key identifies the client, even from a trusted IP
        if trusted:
            return None  # bypass: no key (or unknown key) from a trusted IP
        raise AuthError("invalid or missing API key")

    def apply(self, request: Request, endpoint: str, body: dict) -> dict:
        ip = request.client.host if request.client else "?"
        client = self.authenticate(request)
        if client is None:
            self._log_main(ip, endpoint, body)
            return body
        original = json.loads(json.dumps(body))
        try:
            cleaned = client.handler(endpoint, body)
        except RejectRequest:
            self._log_client(client, ip, endpoint, original, original, rejected=True)
            raise
        if not isinstance(cleaned, dict):
            raise RuntimeError(f"filter '{client.name}' must return a dict")
        self._log_client(client, ip, endpoint, original, cleaned)
        return cleaned

    def _log_main(self, ip: str, endpoint: str, body: dict) -> None:
        header = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} | client=(bypass IP) | ip={ip} | {endpoint}"
                  " | modified=no")
        self.main_logger.info("\n".join([header] + self._render_lines(body, None, "request")))

    def _log_client(self, client: Client, ip: str, endpoint: str,
                    original: dict, cleaned: dict, rejected: bool = False) -> None:
        modified = original != cleaned
        header = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} | client={client.name} | ip={ip} | {endpoint}"
                  f" | modified={'yes' if modified else 'no'}{' | REJECTED' if rejected else ''}")
        lines = [header]
        if modified:
            lines.extend(self._render_lines(original, client, "original"))
            lines.extend(self._render_lines(cleaned, client, "modified"))
        else:
            lines.extend(self._render_lines(cleaned, client, "request"))
        client.logger.info("\n".join(lines))

    def _render_lines(self, payload: dict, client: Client | None, label: str) -> list[str]:
        if client is not None and client.log_keys:
            shown = [k for k in client.log_keys if k in payload]
        elif client is not None:
            hide = list(self.hide_fields) + [k for k in client.hide_keys if k not in self.hide_fields]
            shown = [k for k in payload if k not in hide]
        else:
            shown = [k for k in payload if k not in self.hide_fields]
        hidden = [k for k in payload if k not in shown]
        lines = [f"  {label}:"]
        for key in shown:
            lines.extend(_field_lines(key, payload[key], "    "))
        lines.append(f"  hidden:   {', '.join(hidden) if hidden else '-'}")
        return lines
