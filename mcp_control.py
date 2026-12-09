"""Local connector diagnostics and operator-only OAuth pairing."""
import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx2

from fastmcp import Client

from connector_oauth import OAuthState
from development_config import (FLOW_CHROME_MARKER, McpSource, flow_profile_path, load_development_config,
                                supports_managed_flow_profile)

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


def _chrome_option(args, *names):
    for index, arg in enumerate(args):
        name, equal, value = arg.partition('=')
        if name.casefold() in names:
            return value if equal else args[index + 1] if index + 1 < len(args) else None
    return None


def _find_chrome(provider: McpSource) -> Path:
    override = _chrome_option(provider.args, '--executablepath', '--executable-path', '-e')
    if override and provider.command is not None:
        executable = (provider.command.parent / override).resolve()
        if executable.is_file() and executable.name.casefold() == 'chrome.exe':
            return executable
        raise ValueError('The configured Chrome executable could not be found.')
    channel = _chrome_option(provider.args, '--channel')
    if channel and channel.casefold() != 'stable':
        raise ValueError('Set --executablePath to the matching Chrome executable before opening a non-stable channel.')

    import winreg

    app_paths = r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe'
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, app_paths) as item:
                value, _ = winreg.QueryValueEx(item, '')
            executable = Path(value)
            if executable.is_file() and executable.name.casefold() == 'chrome.exe':
                return executable
        except OSError:
            pass
    for name in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
        if base := os.environ.get(name):
            executable = Path(base) / 'Google' / 'Chrome' / 'Application' / 'chrome.exe'
            if executable.is_file():
                return executable
    raise ValueError('Install Google Chrome or set --executablePath in the provider arguments.')


def _profile_is_open(profile: Path) -> bool:
    import psutil

    for process in psutil.process_iter(['name', 'cmdline']):
        try:
            if (process.info.get('name') or '').casefold() != 'chrome.exe':
                continue
            current = _chrome_option(process.info.get('cmdline') or [], '--user-data-dir')
            if current and Path(current).resolve() == profile:
                return True
        except (OSError, psutil.AccessDenied, psutil.NoSuchProcess):
            continue
    return False


def flow_login(state: Path, workspace: Path) -> int:
    """Open the Flow profile once for user sign-in and opt into future headless starts."""
    config = load_development_config(state / 'development.toml', workspace)
    provider = next((item for item in config.providers if item.name == 'chrome_devtools'), None)
    if provider is None:
        raise ValueError('Configure the local chrome_devtools provider before Flow sign-in.')
    if not supports_managed_flow_profile(provider):
        raise ValueError('Flow sign-in setup needs a local Chrome provider without a browser attachment, profile override or external Chrome DevTools configuration.')
    profile = flow_profile_path(state)
    if _profile_is_open(profile):
        raise ValueError('The Flow Chrome profile is in use. Close its login window or stop its MCP first.')
    executable = _find_chrome(provider)
    profile.mkdir(exist_ok=True)
    command = [str(executable), f'--user-data-dir={profile}', '--new-window', 'https://flow.google.com/']
    if proxy := _chrome_option(provider.args, '--proxyserver', '--proxy-server'):
        command.insert(-1, f'--proxy-server={proxy}')
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 8
        while not _profile_is_open(profile):
            if time.monotonic() >= deadline or process.poll() not in (None, 0):
                raise ValueError('Chrome did not open the Flow profile. The prior MCP configuration is still active.')
            time.sleep(0.15)
        (state / FLOW_CHROME_MARKER).touch()
    except (OSError, ValueError):
        if process.poll() is None:
            process.terminate()
        raise
    print('Sign in to Flow. Close its Chrome window, then start or restart the MCP.')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description='Inspect or pair the local Gemini MCP connector.')
    parser.add_argument('action', choices=('doctor', 'pair', 'revoke', 'flow-login'))
    parser.add_argument('--state', type=Path, default=ROOT / '.local')
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    parser.add_argument('--workspace', type=Path, default=ROOT / 'workspace')
    args = parser.parse_args()
    state = args.state.resolve()
    logging.disable(logging.CRITICAL)
    if args.action == 'flow-login':
        try:
            return flow_login(state, args.workspace.resolve())
        except (OSError, ValueError) as error:
            print(str(error))
            return 1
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
