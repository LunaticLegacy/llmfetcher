"""Bounded remote model discovery, independent of Agent construction."""
from __future__ import annotations

from dataclasses import dataclass
import json
import socket
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from urllib.request import HTTPRedirectHandler, Request, build_opener


@dataclass(frozen=True)
class ModelInfo:
    """Provider model ID and optional human-readable label."""
    id: str
    name: str


@dataclass(frozen=True)
class ModelList:
    """Normalized discoveries; has_more marks bounded, incomplete results."""
    models: tuple[ModelInfo, ...]
    has_more: bool = False


class ModelDiscoveryError(ValueError):
    """Safe public failure, without response bodies, URLs or credentials."""
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


def _validate_url(value: str) -> str:
    parts = urlsplit(value)
    if (parts.scheme not in {'http', 'https'} or not parts.hostname
            or parts.username is not None or parts.password is not None or parts.fragment):
        raise ModelDiscoveryError('Model discovery requires an HTTP(S) URL without embedded credentials or fragments')
    return value


def model_list_url(provider: str, api_url: str = '', models_url: str = '') -> str:
    """Resolve the discovery endpoint without guessing across arbitrary hosts."""
    if provider not in {'openai', 'anthropic', 'litellm', 'kimi-code', 'codex'}:
        raise ModelDiscoveryError('Remote model discovery is unsupported for this provider')
    if models_url.strip():
        return _validate_url(models_url.strip())
    defaults = {'openai': 'https://api.openai.com/v1',
                'anthropic': 'https://api.anthropic.com',
                'kimi-code': 'https://api.kimi.com/coding/v1'}
    base = api_url.strip() or defaults.get(provider, '')
    if not base:
        raise ModelDiscoveryError('An API URL is required for this provider')
    _validate_url(base)
    parts = urlsplit(base)
    if parts.query:
        raise ModelDiscoveryError('API base URL must not contain a query string')
    path = parts.path.rstrip('/')
    if parts.hostname == 'api.deepseek.com' and path in {'', '/v1', '/anthropic', '/anthropic/v1'}:
        path = '/models'
    elif provider == 'anthropic' and not path.endswith('/v1'):
        path += '/v1/models'
    else:
        path += '/models'
    return urlunsplit((parts.scheme, parts.netloc, path, '', ''))


class _NoRedirect(HTTPRedirectHandler):
    """Never forward authentication to a redirect target."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def list_models(provider: str, api_key: str = '', api_url: str = '',
                models_url: str = '', timeout: float = 10) -> ModelList:
    """Fetch models, deduplicating IDs and following bounded cursor pagination.

    Missing metadata is tolerated; missing IDs, invalid JSON and malformed lists
    fail explicitly. No inference request is sent. Redirects are not followed.
    """
    endpoint = model_list_url(provider, api_url, models_url)
    headers = {'Accept': 'application/json'}
    if provider == 'anthropic' and urlsplit(endpoint).hostname != 'api.deepseek.com':
        if api_key:
            headers['x-api-key'] = api_key
        headers['anthropic-version'] = '2023-06-01'
    elif api_key:
        headers['Authorization'] = f'Bearer {api_key}'
    opener = build_opener(_NoRedirect())
    deadline = time.monotonic() + max(.1, min(float(timeout), 30))
    models: dict[str, ModelInfo] = {}
    seen_cursors: set[str] = set()
    more = False
    for _ in range(20):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ModelDiscoveryError('Model discovery timed out', 504)
        try:
            with opener.open(Request(endpoint, headers=headers), timeout=remaining) as response:
                payload = response.read(4 * 1024 * 1024 + 1)
            if len(payload) > 4 * 1024 * 1024:
                raise ModelDiscoveryError('Model discovery response is too large', 502)
            document = json.loads(payload)
        except HTTPError as exc:
            if exc.code in {401, 403}:
                raise ModelDiscoveryError('Model discovery authentication or permission denied', exc.code) from None
            if exc.code in {404, 405, 501}:
                raise ModelDiscoveryError('Model list endpoint is unavailable; enter a model ID manually', 422) from None
            if exc.code == 429:
                raise ModelDiscoveryError('Model discovery rate limit exceeded', 429) from None
            raise ModelDiscoveryError('Model discovery upstream HTTP error', 502) from None
        except (TimeoutError, socket.timeout):
            raise ModelDiscoveryError('Model discovery timed out', 504) from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise ModelDiscoveryError('Model discovery timed out', 504) from None
            raise ModelDiscoveryError('Cannot connect to the model list endpoint', 502) from None
        except OSError:
            raise ModelDiscoveryError('Cannot connect to the model list endpoint', 502) from None
        except (json.JSONDecodeError, UnicodeError):
            raise ModelDiscoveryError('Model discovery returned invalid JSON', 502) from None
        if not isinstance(document, dict) or not isinstance(document.get('data'), list):
            raise ModelDiscoveryError('Model discovery returned an invalid model list', 502)
        for row in document['data']:
            if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id'].strip():
                raise ModelDiscoveryError('Model discovery returned an invalid model ID', 502)
            model_id = row['id']
            name = row.get('display_name') or row.get('name') or model_id
            models[model_id] = ModelInfo(model_id, name if isinstance(name, str) else model_id)
        more = document.get('has_more') is True
        if not more:
            break
        cursor = document.get('last_id')
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ModelDiscoveryError('Model discovery returned an invalid pagination cursor', 502)
        seen_cursors.add(cursor)
        parts = urlsplit(endpoint)
        query = dict(parse_qsl(parts.query))
        query['after_id'] = cursor
        endpoint = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ''))
    return ModelList(tuple(sorted(models.values(), key=lambda item: item.id)), more)
