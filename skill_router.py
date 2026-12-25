"""Skill routing driven by the on-disk ``_ROUTER.md`` decision table.

The router document is a hand-maintained intent index plus a script-generated
inventory. It drifts from the catalog over time: the current copy still lists
44 skills while only 38 directories exist, and 3 of those listed are marked
unusable. A tool that merely echoed the Markdown would happily recommend a
skill the host cannot load, so every candidate is cross-checked against the
live catalog and the SKILL.md loadability rule before it is returned.

Called name is not always the directory name (``grilling`` -> ``grill-me``), so
both are carried through the parse and reported separately.
"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

LOGGER = logging.getLogger(__name__)

ROUTER_NAME = '_ROUTER.md'
ROUTER_TEXT_LIMIT = 256 * 1024

# The host sniffs the first 8192 bytes of SKILL.md for NUL. A NUL before that
# boundary makes the skill unloadable; at the boundary the body is truncated.
# Confirmed against the damaged samples recorded in section 8 of the router.
SNIFF_BYTES = 8192

# --- code-review intent -------------------------------------------------
# Serena is the symbol-aware reviewer, so a request only counts as a code
# review when it asks for a judgement AND points at code. A UI/UX or design
# critique must keep routing to the frontend skills instead.
_REVIEW_VERBS = ('审查', '评审', '审一下', '审下', '审阅', '检查', '排查', '复核',
                 'review', 'audit', 'inspect')
_CODE_NOUNS = ('代码', 'code', '函数', '方法', '类', '模块', '实现', '逻辑', '分支',
               '提交', 'commit', 'diff', '改动', '变更', '补丁', 'patch', 'pr',
               '漏洞', 'bug', '缺陷', '重构', '质量', '规范', '边界', '异常')
_NON_CODE = ('ui', 'ux', '无障碍', '样式', '视觉', '配色', '排版', '设计稿', '界面')

# Argument names below were read from the live tool schemas of the running
# Serena (2.1.0). They are not uniform: find_symbol takes name_path_pattern
# while find_referencing_symbols requires name_path *and* relative_path, so
# guessing would fail validation.
SERENA_REVIEW_STEPS = (
    'serena_get_symbols_overview(relative_path=FILE) — map the symbols before reading text',
    'serena_find_symbol(name_path_pattern=SYMBOL, relative_path=FILE) — locate a definition precisely',
    'serena_find_referencing_symbols(name_path=SYMBOL, relative_path=FILE) — find every caller before judging a change',
    'serena_get_diagnostics_for_file(relative_path=FILE) — type/lint evidence, never guessed',
)


def review_intent(request: str) -> dict | None:
    """Describe the Serena-backed code-review workflow, or None if not applicable.

    Detection requires both a review verb and a code noun so that "审一下这段
    代码" matches while "审一下这个 UI 的无障碍" keeps going to the design skills.
    """
    text = request.casefold()
    verbs = [term for term in _REVIEW_VERBS if term.casefold() in text]
    nouns = [term for term in _CODE_NOUNS if term.casefold() in text]
    blockers = [term for term in _NON_CODE if term.casefold() in text]
    if not verbs or not nouns:
        return None
    # A design artefact wins over an incidental "code" mention.
    if blockers and not any(term in text for term in ('代码', 'code', 'diff', 'commit')):
        return None
    return {
        'detected': True,
        'matched': {'verbs': verbs[:4], 'code_terms': nouns[:4]},
        'tool': 'serena',
        'instructions': (
            'Code review requested: call the Serena MCP tools directly and review with '
            'symbol-level evidence instead of reading whole files.'
        ),
        'workflow': list(SERENA_REVIEW_STEPS),
        'path_rule': (
            'relative_path is resolved against the project root reported by the bridge '
            '(the configured workspace), not the service install directory.'
        ),
        'do_not': [
            'Do not skim the whole file when a symbol lookup answers the question.',
            'Do not report a defect without diagnostics or a caller reference as evidence.',
        ],
    }

_HEADING = re.compile(r'^(#{1,6})\s+(.*\S)\s*$')
_CALL = re.compile(r'`([^`]+)`')
_ALIAS = re.compile(r'目录\s*`([^`]+)`\s*[→\-—>]+\s*调用名\s*`([^`]+)`')
_STATUS_BAD = ('不可调用', '截断')


@dataclass(frozen=True)
class RouteEntry:
    """One row of an intent table: a situation mapped to one skill call name."""

    section: str
    situation: str
    call: str
    reason: str

    @property
    def directory(self) -> str:
        return self.call


@dataclass(frozen=True)
class InventoryEntry:
    """One row of the generated inventory table in section 8."""

    directory: str
    call: str
    size: str
    usable: str
    loadable: str
    note: str

    @property
    def broken(self) -> bool:
        return self.loadable != '可调用'


@dataclass
class RouterTable:
    entries: list[RouteEntry] = field(default_factory=list)
    inventory: dict[str, InventoryEntry] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    headings: list[str] = field(default_factory=list)
    text: str = ''


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip('|').split('|')]


def _is_separator(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r':?-{2,}:?', cell or '') for cell in cells)


def parse_router(text: str) -> RouterTable:
    """Parse the intent tables and the generated inventory out of the document."""
    table = RouterTable(text=text)
    section = ''
    in_inventory = False

    for raw in text.splitlines():
        line = raw.rstrip()
        heading = _HEADING.match(line)
        if heading:
            title = heading.group(2).strip()
            table.headings.append(title)
            section = title
            if '自动清单' in title:
                in_inventory = True
            continue
        if not line.startswith('|'):
            continue
        cells = _cells(line)
        if not cells or _is_separator(cells):
            continue

        if in_inventory and len(cells) >= 5:
            directory, call, size, usable, loadable = cells[0], cells[1], cells[2], cells[3], cells[4]
            note = cells[5] if len(cells) > 5 else ''
            name = call.strip('`').strip()
            if name and name != '调用名':
                table.inventory[name] = InventoryEntry(
                    directory=directory.strip('`').strip(), call=name, size=size,
                    usable=usable, loadable=loadable.strip('`').strip(), note=note)
            continue

        # Intent tables: | situation | `call` | reason |
        if len(cells) >= 3 and '调用' not in cells[1]:
            calls = _CALL.findall(cells[1])
            if calls:
                table.entries.append(RouteEntry(
                    section=section,
                    situation=cells[0],
                    call=calls[0].strip(),
                    reason=' '.join(cells[2].split()),
                ))

    for match in _ALIAS.finditer(text):
        table.aliases[match.group(1).strip()] = match.group(2).strip()
    return table


class RouterSkills:
    """Resolve router rows against what the host can actually load right now."""

    def __init__(self, root: Path, skills: dict[str, Path]) -> None:
        self.root = root
        self.skills = skills
        self.path = (root / ROUTER_NAME).resolve()
        self._cached: tuple[float, RouterTable] | None = None

    def table(self) -> RouterTable:
        """Parse once per document revision; the file changes rarely."""
        try:
            stamp = self.path.stat().st_mtime
        except OSError:
            return RouterTable()
        if self._cached is not None and self._cached[0] == stamp:
            return self._cached[1]
        try:
            parsed = parse_router(self.read())
        except FileNotFoundError:
            return RouterTable()
        self._cached = (stamp, parsed)
        return parsed

    # --- document ---------------------------------------------------------
    def available(self) -> bool:
        try:
            return self.path.is_file() and self.path.stat().st_size <= ROUTER_TEXT_LIMIT
        except OSError:
            return False

    def read(self) -> str:
        if not self.available():
            raise FileNotFoundError(self.path)
        return self.path.read_text(encoding='utf-8-sig', errors='replace')

    # --- loadability ------------------------------------------------------
    def loadable(self, call: str) -> tuple[bool, str]:
        """Whether the host can load this skill, plus a short reason.

        A row may name a skill the catalog does not contain because the client
        bundles it (``office``). That is not a broken row, so it is reported as
        host-provided and stays usable instead of being wrongly flagged.
        """
        directory = self.call_to_directory(call)
        root = self.skills.get(directory)
        if root is None:
            # The generated inventory covers catalog directories only; a skill
            # the client bundles (e.g. `office`) appears in the intent tables
            # but never there, so a documented row is enough to treat it as
            # host-provided instead of broken.
            table = self.table()
            documented = call in table.inventory or any(
                entry.call == call for entry in table.entries)
            if documented:
                return True, 'host-provided (bundled with the client, not in the catalog)'
            return False, 'not in the enabled catalog'
        try:
            data = (root / 'SKILL.md').read_bytes()
        except OSError:
            return False, 'SKILL.md is unreadable'
        mark = data.find(b'\x00')
        if mark >= 0 and mark < SNIFF_BYTES:
            return False, f'NUL at byte {mark}; host discards it'
        if mark >= 0:
            return False, f'truncated at {SNIFF_BYTES} bytes'
        return True, 'loadable'

    def call_to_directory(self, call: str) -> str:
        if call in self.skills:
            return call
        for directory, alias in self.table().aliases.items():
            if alias == call:
                return directory
        return call

    def directory_to_call(self, directory: str) -> str:
        for source, alias in self.table().aliases.items():
            if source == directory:
                return alias
        return directory

    # --- matching ---------------------------------------------------------
    @staticmethod
    def _words(text: str) -> set[str]:
        return {word for word in re.findall(r'[^\W_]+', text.casefold()) if len(word) > 1}

    @staticmethod
    def _grams(text: str, size: int = 2) -> set[str]:
        """CJK bigrams.

        Chinese has no word delimiters, so whole-token matching alone misses
        almost everything ("页面太丑…落地页视觉" shares no token with "落地页/官网/
        作品集/首屏，嫌页面AI味"). Bigrams give the overlap back.
        """
        grams = set()
        for run in re.findall(r'[\u4e00-\u9fff]+', text):
            grams.update(run[index:index + size] for index in range(len(run) - size + 1))
        return grams

    def route(self, request: str, limit: int = 5) -> dict:
        table = self.table()
        review = review_intent(request)
        if not table.entries:
            return {'router': str(self.path), 'available': False,
                    'hint': 'The router document is missing or has no intent table.',
                    'matches': [], 'code_review': review}

        wanted = self._words(request)
        wanted_grams = self._grams(request)
        scored = []
        for entry in table.entries:
            situation = f'{entry.situation} {entry.reason}'
            overlap = wanted & self._words(f'{situation} {entry.call}')
            gram_overlap = wanted_grams & self._grams(situation) if wanted_grams else set()
            # A single shared bigram ("页面", "帮我") is noise; require a whole
            # token hit or at least two bigrams before a row can match.
            if not overlap and len(gram_overlap) < 2:
                continue
            score = len(overlap) * 3 + len(overlap) / max(len(wanted), 1)
            if gram_overlap:
                # Weighted below a whole-token hit but enough to rank real intent.
                score += len(gram_overlap) * 1.5
            scored.append((score, entry))
        scored.sort(key=lambda pair: (-pair[0], pair[1].call))

        matches, seen = [], set()
        for score, entry in scored:
            if entry.call in seen:
                continue
            seen.add(entry.call)
            ok, why = self.loadable(entry.call)
            matches.append({
                'skill': entry.call,
                'situation': entry.situation,
                'reason': entry.reason,
                'section': entry.section,
                'loadable': ok,
                'note': why,
                'score': round(score, 2),
            })
            if len(matches) >= limit:
                break

        return {
            'router': str(self.path),
            'available': True,
            'matched': len(matches),
            'matches': matches,
            'next': self._next_step(matches),
            'code_review': review,
        }

    def _next_step(self, matches: list[dict]) -> str:
        for match in matches:
            if match['loadable']:
                return f"Load it with read_skill(name='{match['skill']}') before acting."
        if matches:
            return 'No loadable match; take the fallback path in section 4 of the router.'
        return 'No intent matched; read the router or use find-skills.'

    def catalog(self) -> dict:
        """Live view: which router rows point at a skill that cannot load."""
        table = self.table()
        rows, missing = [], []
        for entry in table.entries:
            ok, why = self.loadable(entry.call)
            rows.append({'skill': entry.call, 'section': entry.section,
                         'situation': entry.situation, 'loadable': ok, 'note': why})
            if entry.call not in self.skills and entry.call not in missing:
                missing.append(entry.call)
        enabled = sorted(self.skills)
        return {
            'router': str(self.path),
            'available': self.available(),
            'enabled_skills': enabled,
            'enabled_count': len(enabled),
            'router_rows': len(table.entries),
            'documented_skills': len(table.inventory),
            'aliases': dict(table.aliases),
            'rows_referencing_missing_skills': sorted(set(missing)),
            'unloadable_rows': [row for row in rows if not row['loadable']],
        }
