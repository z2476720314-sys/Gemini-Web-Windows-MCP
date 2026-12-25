"""Local connector diagnostics and operator-only OAuth pairing."""
import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx2

from fastmcp import Client

from connector_oauth import OAuthState

ROOT = Path(__file__).resolve().parent
DEFAULT_PORT = 18768


def _read_origin(state: Path, key: str) -> str | None:
    link = state / 'desktop-link.txt'
    if not link.is_file():
        return None
    parts = urlsplit(link.read_text(encoding='ascii').strip())
    if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
            or parts.path != f'/{key}/mcp' or parts.query or parts.fragment):
        raise ValueError('The configured desktop link is invalid.')
    return f'https://{parts.netloc}'


async def _mcp_probe(url: str) -> dict:
    try:
        async with Client(url, timeout=8, init_timeout=8) as client:
            tools = await client.list_tools()
            names = {item.name for item in tools}
            if 'get_local_access' not in names:
                return {'status': 'failed', 'reason': 'local_access_tool_missing', 'tool_count': len(names)}
            result = await client.call_tool_mcp('get_local_access', {})
            if result.is_error:
                return {'status': 'failed', 'reason': 'permission_probe_rejected'}
            info = client.server_info
            return {'status': 'ready', 'version': info.version if info else None, 'tool_count': len(names)}
    except Exception as error:
        return {'status': 'failed', 'reason': type(error).__name__}


def _oauth_probe(origin: str) -> dict:
    try:
        with httpx2.Client(base_url=origin, timeout=8, follow_redirects=False) as client:
            resource = client.get('/.well-known/oauth-protected-resource/mcp')
            resource.raise_for_status()
            metadata = resource.json()
            issuers = metadata.get('authorization_servers', [])
            if metadata.get('resource') != origin + '/mcp' or origin not in [str(issuer).rstrip('/') for issuer in issuers]:
                return {'status': 'failed', 'reason': 'incorrect_resource_metadata'}

            auth = client.get('/.well-known/oauth-authorization-server')
            auth.raise_for_status()
            authorization = auth.json()
            if (authorization.get('registration_endpoint') != origin + '/register'
                    or 'S256' not in authorization.get('code_challenge_methods_supported', [])):
                return {'status': 'failed', 'reason': 'oauth_registration_or_pkce_missing'}

            challenge = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream'}, json={
                'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                'params': {'protocolVersion': '2025-11-25', 'capabilities': {},
                           'clientInfo': {'name': 'gemini-mcp-doctor', 'version': '1'}},
            })
            header = challenge.headers.get('WWW-Authenticate', '')
            if (challenge.status_code != 401 or not header.lower().startswith('bearer ')
                    or f'resource_metadata="{origin}/.well-known/oauth-protected-resource/mcp"' not in header):
                return {'status': 'failed', 'reason': 'oauth_mcp_challenge_missing', 'http_status': challenge.status_code}
            return {'status': 'ready', 'checked': 'discovery_pkce_and_bearer_challenge'}
    except Exception as error:
        return {'status': 'failed', 'reason': type(error).__name__}


async def diagnose(state: Path, port: int) -> dict:
    key = (state / 'connection-key').read_text(encoding='ascii').strip()
    local = await _mcp_probe(f'http://127.0.0.1:{port}/{key}/mcp')
    try:
        origin = _read_origin(state, key)
    except (ValueError, OSError, UnicodeError) as error:
        return {'local': local, 'https': {'status': 'failed', 'reason': type(error).__name__},
                'oauth': {'status': 'skipped'}}
    if origin is None:
        return {'local': local, 'https': {'status': 'not_configured'}, 'oauth': {'status': 'not_configured'}}
    https, oauth = await asyncio.gather(
        _mcp_probe(f'{origin}/{key}/mcp'), asyncio.to_thread(_oauth_probe, origin),
    )
    return {'local': local, 'https': https, 'oauth': oauth}


def main() -> int:
    parser = argparse.ArgumentParser(description='Inspect or pair the local Gemini MCP connector.')
    parser.add_argument('action', choices=('doctor', 'pair', 'revoke'))
    parser.add_argument('--state', type=Path, default=ROOT / '.local')
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    state = args.state.resolve()
    logging.disable(logging.CRITICAL)
    if not (state / 'connection-key').is_file():
        print('MCP has not created local state. Start the installed service first.')
        return 1
    if args.action == 'doctor':
        try:
            report = asyncio.run(diagnose(state, args.port))
        except (OSError, UnicodeError) as error:
            print(json.dumps({'local': {'status': 'failed', 'reason': type(error).__name__}}))
            return 1
        print(json.dumps(report, indent=2))
        return int(any(step['status'] == 'failed' for step in report.values()))
    oauth = OAuthState(state / 'connector-oauth.sqlite3')
    if args.action == 'revoke':
        oauth.revoke_all()
        print('OAuth pairings revoked.')
        return 0
    try:
        origin = _read_origin(state, (state / 'connection-key').read_text(encoding='ascii').strip())
        if origin is None:
            raise ValueError('No HTTPS connector.')
    except (ValueError, OSError, UnicodeError):
        print('The HTTPS connector is unavailable. Run doctor first.')
        return 1
    print(f'Gemini OAuth connector URL: {origin}/mcp')
    print('One-time code (valid 10 minutes): ' + oauth.new_pairing_code())
    return 0


if __name__ == '__main__':
    sys.exit(main())
