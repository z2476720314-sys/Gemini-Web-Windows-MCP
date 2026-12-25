import re
from collections.abc import Mapping

from fastmcp.server.middleware import Middleware
from mcp.types import TextContent, EmbeddedResource, BlobResourceContents


_PATTERNS = (
    ('private_key', re.compile(
        r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----', re.S)),
    ('openai_key', re.compile(r'\bsk-[A-Za-z0-9_-]{20,}\b')),
    ('anthropic_key', re.compile(r'\bsk-ant-[A-Za-z0-9_-]{20,}\b')),
    ('github_token', re.compile(r'\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b')),
    ('github_pat', re.compile(r'\bgithub_pat_[A-Za-z0-9_]{20,}\b')),
    ('google_api_key', re.compile(r'\bAIza[0-9A-Za-z_-]{30,45}\b')),
    ('aws_access_key', re.compile(r'\b(?:AKIA|ASIA)[0-9A-Z]{16}\b')),
    ('slack_token', re.compile(r'\bxox[baprs]-[A-Za-z0-9-]{10,}\b')),
    ('jwt', re.compile(r'\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b')),
    ('bearer_token', re.compile(r'(?i)\b(Bearer\s+)[A-Za-z0-9._~+/-]{24,}=*')),
    ('basic_auth', re.compile(r'(?i)\b(Basic\s+)[A-Za-z0-9+/=]{16,}')),
    ('authorization_header', re.compile(
        r'(?im)^(\s*Authorization\s*:\s*)(?!Bearer\b|Basic\b)(\S.*)$')),
    ('password_assignment', re.compile(
        r'(?i)\b((?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)\s*[:=]\s*)([\'"]?)[^\s\'"]{8,}\2')),
)


def _replace(match: re.Match) -> str:
    groups = [group for group in match.groups() if group is not None]
    if groups and len(groups) >= 1 and groups[0] and match.lastindex:
        return f'{groups[0]}[REDACTED:{_kind_for(match)}]'
    return '[REDACTED]'


def _kind_for(match: re.Match) -> str:
    pattern = match.re
    for kind, compiled in _PATTERNS:
        if compiled is pattern:
            return kind
    return 'secret'


def redact_text(text: str) -> str:
    if not isinstance(text, str) or not text:
        return text
    result = text
    for kind, pattern in _PATTERNS:
        if pattern.groups:
            result = pattern.sub(lambda m, k=kind: f'{m.group(1)}[REDACTED:{k}]', result)
        else:
            result = pattern.sub(f'[REDACTED:{kind}]', result)
    return result


def redact_structure(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {key: redact_structure(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_structure(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_structure(item) for item in value)
    return value


class SecretRedactionMiddleware(Middleware):
    """Mask common credential formats before tool output reaches the model."""

    async def on_call_tool(self, context, call_next):
        result = await call_next(context)
        content = []
        changed = False
        for block in getattr(result, 'content', []) or []:
            if isinstance(block, TextContent):
                masked = redact_text(block.text)
                if masked != block.text:
                    changed = True
                    block = block.model_copy(update={'text': masked})
            elif isinstance(block, EmbeddedResource):
                resource = getattr(block, 'resource', None)
                if isinstance(resource, BlobResourceContents) and (resource.mime_type or '').startswith('text/'):
                    # Text embedded resources can carry secrets; do not expose their raw text.
                    changed = True
                    continue
            content.append(block)
        structured = getattr(result, 'structured_content', None)
        cleaned = redact_structure(structured) if structured is not None else None
        if changed or cleaned != structured:
            return result.model_copy(update={'content': content, 'structured_content': cleaned})
        return result
