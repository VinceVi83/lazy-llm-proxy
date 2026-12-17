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


class RejectRequest(Exception):
    """Raised by a filter to refuse a request (HTTP 403)."""


class AuthError(Exception):
    """Raised when the API key is missing or invalid (HTTP 401)."""


class Client:
    """A configured client: name, API key, displayed log keys and filter handler."""

    def __init__(self, name: str, api_key: str, log_keys: list[str], handler: Any):
        self.name = name
        self.api_key = api_key
        self.log_keys = log_keys
        self.handler = handler


class RouterFilter:
    """Loads the YAML and the filters at startup, then authenticates, filters and logs."""

    def __init__(self, config_path: str):
        router_cfg = self._read_yaml(config_path)
        items = router_cfg.get("trusted_ips") or []
        if not isinstance(items, list):
            raise SystemExit("[router_filter] 'trusted_ips' must be a list")
        self.trusted = self._parse_trusted(items)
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
        self.logger = self._build_logger(router_cfg.get("request_log", "requests.log"))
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
    def _build_logger(path: str) -> logging.Logger:
        logger = logging.getLogger("router_filter.requests")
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
            log_keys = entry.get("filter") or []
            if not isinstance(log_keys, list):
                raise SystemExit(f"[router_filter] client '{name}': 'filter' must be a list")
            path = self.filters_dir / f"{name}_filter.py"
            if not path.exists():
                path.write_text(CFG_FILTER_TEMPLATE.format(name=name), encoding="utf-8")
            handler = self._import_filter(name, path)
            self.by_key[key] = Client(name, key, [str(k) for k in log_keys], handler)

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
        if self._is_trusted(ip):
            return None
        client = self.by_key.get(self._extract_key(request))
        if client is None:
            raise AuthError("invalid or missing API key")
        return client

    def apply(self, request: Request, endpoint: str, body: dict) -> dict:
        ip = request.client.host if request.client else "?"
        client = self.authenticate(request)
        if client is None:
            self._log("(bypass IP)", ip, endpoint, body, body, [])
            return body
        original = json.loads(json.dumps(body))
        try:
            cleaned = client.handler(endpoint, body)
        except RejectRequest:
            self._log(client.name, ip, endpoint, original, original, client.log_keys, rejected=True)
            raise
        if not isinstance(cleaned, dict):
            raise RuntimeError(f"filter '{client.name}' must return a dict")
        self._log(client.name, ip, endpoint, original, cleaned, client.log_keys)
        return cleaned

    def _log(self, name, ip, endpoint, original, cleaned, log_keys, rejected=False) -> None:
        modified = original != cleaned
        shown = {k: cleaned[k] for k in log_keys if k in cleaned}
        hidden = [k for k in original if k not in log_keys]
        lines = [
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} | client={name} | ip={ip} | {endpoint}"
            f" | modified={'yes' if modified else 'no'}{' | REJECTED' if rejected else ''}"
        ]
        if modified:
            before = {k: original[k] for k in log_keys if k in original}
            lines.append(f"  original: {json.dumps(before, ensure_ascii=False)}")
            lines.append(f"  modified: {json.dumps(shown, ensure_ascii=False)}")
        else:
            lines.append(f"  request:  {json.dumps(shown, ensure_ascii=False)}")
        lines.append(f"  hidden:   {', '.join(hidden) if hidden else '-'}")
        self.logger.info("\n".join(lines))
