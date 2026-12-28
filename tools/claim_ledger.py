"""Single canonical bot-maintained claim ledger per contributor.

Each contributor owns at most one open claim issue labelled `claim-ledger`, whose body holds a fenced
`skyrim-claim-ledger-v1` TSV block maintained by the bot. Contributors post compact `claim`/`release`
command comments (via `./sr claim` / `./sr release`), and `reconcile()` applies every rule in one
pure in-memory pass with zero network calls:

- Matched RVAs (in `data/progress.json`) are removed.
- Active RVAs expire after `CLAIM_LAPSE` (24h) into a per-RVA `cooldown` (24h, same author only).
- Open non-draft PRs hold only the RVAs in their own `skyrim-claim-v1` block (`in_pr`), never
  extending any untouched RVA on the same ledger.
- Voluntary `release` frees `active` RVAs immediately (no cooldown; cooldown applies only on lapse).
- Per-account cap (`MAX_ACCOUNT_CLAIM_RVAS = 1000`) counts `active + in_pr` RVAs together.
- Cross-author conflicts resolve oldest-first by `(created_at, comment_id)`.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re

import claims

LEDGER_LABEL = 'claim-ledger'
LEDGER_MARKER = 'skyrim-claim-ledger-v1'
SUNSET_MARKER = 'skyrim-claim-sunset-v1'
SUNSET_RE = re.compile(r'<!--\s*skyrim-claim-sunset-v1\s+deadline=([0-9T:.\-+Z]+)\s*-->')
SUNSET_CLOSED_COMMENT = (
    'Closed: legacy multi-issue claim expired after its 24-hour migration notice. '
    'Use your single `claim-ledger` issue (via `./sr claim` / `./sr release`) to continue.'
)
META_RE = re.compile(r'<!--\s*skyrim-claim-ledger-meta\s+last_comment_id=(\d+)\s*-->')
CMD_RE = re.compile(
    r'<!--\s*skyrim-claim-cmd-v1\s+action=(claim|release)\s+build=([A-Za-z0-9._-]+)\s*-->'
)
BLOCK_RE = re.compile(r'```[ \t]*text\s*\r?\n' + re.escape(LEDGER_MARKER) + r'[ \t]+([^\r\n]+)\r?\n(.*?)```', re.S)
RANGE_RE = re.compile(r'^(0x[0-9a-fA-F]+)(?:-(0x[0-9a-fA-F]+))?$')

CLAIM_LAPSE = timedelta(hours=24)
RECLAIM_COOLDOWN = timedelta(hours=24)
MAX_ACCOUNT_CLAIM_RVAS = 1000
VALID_STATES = ('active', 'in_pr', 'cooldown')


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _ts(value):
    return claims.stamp(value)


def _fmt_range(start, end):
    return f'0x{start:x}' if end == start + 1 else f'0x{start:x}-0x{end:x}'


def _parse_range(token):
    m = RANGE_RE.fullmatch(token.strip())
    if not m:
        return None
    start = int(m.group(1), 16)
    end = int(m.group(2), 16) if m.group(2) else start + 1
    if not (0 <= start < end):
        return None
    return start, end


@dataclass(frozen=True)
class Entry:
    start: int
    end: int
    claimed_at: str
    expires_at: str
    state: str
    ref: str = '-'


@dataclass
class Ledger:
    login: str
    build_id: str
    entries: list
    issue_number: int = None
    last_comment_id: int = 0


@dataclass(frozen=True)
class Command:
    action: str
    build_id: str
    entries: tuple
    login: str
    created_at: str
    comment_id: int


def _subtract_intervals(base, cuts):
    """Subtract half-open `cuts` from `[base[0], base[1])`, returning remaining non-empty pieces."""
    pieces = [base]
    for c_start, c_end in cuts:
        nxt = []
        for start, end in pieces:
            if c_end <= start or c_start >= end:
                nxt.append((start, end))
            else:
                if start < c_start:
                    nxt.append((start, c_start))
                if c_end < end:
                    nxt.append((c_end, end))
        pieces = nxt
        if not pieces:
            break
    return pieces


def _intersect_interval(a, b):
    lo, hi = max(a[0], b[0]), min(a[1], b[1])
    return (lo, hi) if lo < hi else None


def _held_count(entries):
    held = [(e.start, e.end) for e in entries if e.state in ('active', 'in_pr')]
    return sum(end - start for start, end in claims.ClaimIntervals(held).entries)


def parse_ledger(body, login='', issue_number=None):
    """Parse a bot-maintained ledger issue body into a `Ledger`."""
    text = body or ''
    meta = META_RE.search(text)
    last_comment_id = int(meta.group(1)) if meta else 0
    block = BLOCK_RE.search(text)
    if not block:
        return Ledger(login=login, build_id='', entries=[], issue_number=issue_number,
                      last_comment_id=last_comment_id)
    build_id = block.group(1).strip()
    entries = []
    for raw_line in block.group(2).splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        span = _parse_range(parts[0])
        state = parts[3]
        if span is None or state not in VALID_STATES:
            continue
        ref = parts[4] if len(parts) >= 5 else '-'
        entries.append(Entry(start=span[0], end=span[1], claimed_at=parts[1], expires_at=parts[2],
                             state=state, ref=ref))
    return Ledger(login=login, build_id=build_id, entries=entries, issue_number=issue_number,
                  last_comment_id=last_comment_id)


def render_ledger(ledger, now=None, cap=MAX_ACCOUNT_CLAIM_RVAS):
    """Render a `Ledger` to its canonical GitHub issue body."""
    ref_time = _iso(now or datetime.now(timezone.utc))
    held = _held_count(ledger.entries)
    ordered = sorted(ledger.entries, key=lambda e: (e.start, e.end, e.state, e.ref))
    lines = [
        f'Contributor: @{ledger.login}',
        f'Build: {ledger.build_id}',
        f'Active + in-PR RVAs: {held} / {cap}',
        f'Updated: {ref_time}',
        '',
        'This ledger is maintained by the PR bot. Request or release RVAs with `./sr claim` / `./sr release`.',
        '',
        '```text',
        f'{LEDGER_MARKER} {ledger.build_id}',
        '# rva[-end]  claimed_at  expires_at  state  ref',
    ]
    for e in ordered:
        lines.append(f'{_fmt_range(e.start, e.end)}  {e.claimed_at}  {e.expires_at}  {e.state}  {e.ref}')
    lines.append('```')
    lines.append(f'<!-- skyrim-claim-ledger-meta last_comment_id={ledger.last_comment_id} -->')
    return '\n'.join(lines) + '\n'


def parse_command(body, login, created_at, comment_id):
    """Parse a `claim`/`release` command comment, or return None if not a command comment."""
    text = body or ''
    head = CMD_RE.search(text)
    if not head:
        return None
    entries = []
    for raw_line in text[head.end():].splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        span = _parse_range(line)
        if span is not None:
            entries.append(span)
    if not entries:
        return None
    merged = tuple(claims.ClaimIntervals(entries).entries)
    return Command(action=head.group(1), build_id=head.group(2), entries=merged,
                   login=login, created_at=created_at, comment_id=int(comment_id))


def render_command(action, build_id, entries):
    """Render a compact `claim` or `release` command comment body."""
    if action not in ('claim', 'release'):
        raise ValueError(f'unknown ledger command action: {action}')
    merged = claims.ClaimIntervals(entries).entries
    lines = [f'<!-- skyrim-claim-cmd-v1 action={action} build={build_id} -->']
    lines += [_fmt_range(a, b) for a, b in merged]
    return '\n'.join(lines) + '\n'


def _canonical_snapshot(ledger):
    return (
        ledger.build_id,
        ledger.last_comment_id,
        tuple(sorted((e.start, e.end, e.claimed_at, e.expires_at, e.state, e.ref) for e in ledger.entries)),
    )


def _split_out_rvas(entries, cuts):
    if not cuts:
        return list(entries)
    out = []
    for e in entries:
        for lo, hi in _subtract_intervals((e.start, e.end), cuts):
            out.append(Entry(start=lo, end=hi, claimed_at=e.claimed_at, expires_at=e.expires_at,
                             state=e.state, ref=e.ref))
    return out


def reconcile(ledgers, commands, open_prs, matched_rvas, build_id, now=None,
              lapse=CLAIM_LAPSE, cooldown=RECLAIM_COOLDOWN, cap=MAX_ACCOUNT_CLAIM_RVAS):
    """Reconcile all contributor ledgers in memory.

    Returns `(updated_ledgers_dict, changed_logins, command_results)`:
    - `updated_ledgers_dict`: `{login_key: Ledger}` (new copies, inputs not mutated)
    - `changed_logins`: sorted list of `login_key` whose canonical snapshot changed
    - `command_results`: list of dicts describing each processed command (`comment_id`, `login`, `action`,
      `accepted`, `rejected` with reasons `taken`/`cooldown`/`cap`/`wrong_build`, `skipped` for `already_held`)
    """
    ref = now or datetime.now(timezone.utc)
    now_iso = _iso(ref)
    cooldown_iso = _iso(ref + cooldown)
    lapse_iso = _iso(ref + lapse)
    matched_cuts = [(r, r + 1) for r in sorted(set(matched_rvas or ()))]

    state = {}
    before = {}
    for key, src in ledgers.items():
        norm = key.casefold()
        copied = Ledger(login=src.login, build_id=src.build_id or build_id,
                        entries=list(src.entries), issue_number=src.issue_number,
                        last_comment_id=src.last_comment_id)
        before[norm] = _canonical_snapshot(copied)
        state[norm] = copied

    # 1. Drop matched RVAs from every ledger.
    if matched_cuts:
        for ledger in state.values():
            ledger.entries = _split_out_rvas(ledger.entries, matched_cuts)

    # Index open non-draft PRs by owner -> [(pr_ref, intervals)].
    pr_map = {}
    for pr in open_prs or ():
        if pr.get('state', 'open') != 'open' or pr.get('draft'):
            continue
        author = ((pr.get('user') or {}).get('login') or '').casefold()
        if not author:
            continue
        parsed = claims.parse_issue(dict(number=pr['number'], body=pr.get('body') or ''))
        if not parsed['entries']:
            continue
        if parsed['build_id'] not in (None, build_id):
            continue
        pr_map.setdefault(author, []).append((f'#{pr["number"]}', parsed['entries']))

    # 2. Sync `in_pr` state from open PRs; closed PRs drop their `in_pr` entries into cooldown.
    for key, ledger in state.items():
        prs = pr_map.get(key, [])
        all_pr_cuts = [(a, b) for _ref, ivs in prs for a, b in ivs]
        updated = []
        for e in ledger.entries:
            if e.state == 'in_pr':
                # Will be re-added below if still covered by an open PR; otherwise moves to cooldown.
                for lo, hi in _subtract_intervals((e.start, e.end), all_pr_cuts):
                    updated.append(Entry(start=lo, end=hi, claimed_at=e.claimed_at,
                                         expires_at=cooldown_iso, state='cooldown', ref='-'))
            elif e.state == 'active':
                for lo, hi in _subtract_intervals((e.start, e.end), all_pr_cuts):
                    updated.append(Entry(start=lo, end=hi, claimed_at=e.claimed_at,
                                         expires_at=e.expires_at, state='active', ref='-'))
            else:
                updated.append(e)
        # Add/refresh exact `in_pr` entries from the PRs (without extending any untouched active RVAs).
        existing_in_pr = {(e.start, e.end, e.ref): e for e in ledger.entries if e.state == 'in_pr'}
        for pr_ref, ivs in prs:
            for a, b in claims.ClaimIntervals(ivs).entries:
                span = (a, b)
                if matched_cuts:
                    pieces = _subtract_intervals(span, matched_cuts)
                else:
                    pieces = [span]
                for lo, hi in pieces:
                    prev = existing_in_pr.get((lo, hi, pr_ref))
                    claimed_at = prev.claimed_at if prev else now_iso
                    updated.append(Entry(start=lo, end=hi, claimed_at=claimed_at,
                                         expires_at=now_iso, state='in_pr', ref=pr_ref))
        ledger.entries = updated

    # 3 & 4. Expire `active` -> `cooldown`, drop expired `cooldown`.
    for ledger in state.values():
        kept = []
        for e in ledger.entries:
            if e.state == 'active' and ref >= _ts(e.expires_at):
                kept.append(Entry(start=e.start, end=e.end, claimed_at=e.claimed_at,
                                  expires_at=cooldown_iso, state='cooldown', ref='-'))
            elif e.state == 'cooldown' and ref >= _ts(e.expires_at):
                continue
            else:
                kept.append(e)
        ledger.entries = kept

    # 5. Process commands oldest-first.
    results = []
    ordered_cmds = sorted(commands or (), key=lambda c: (_ts(c.created_at), c.comment_id))
    for cmd in ordered_cmds:
        key = (cmd.login or '').casefold()
        ledger = state.get(key)
        if ledger is None:
            continue
        if cmd.comment_id <= ledger.last_comment_id:
            continue
        ledger.last_comment_id = cmd.comment_id
        if cmd.build_id != build_id:
            results.append(dict(comment_id=cmd.comment_id, login=ledger.login, action=cmd.action,
                                accepted=[], rejected=[(a, b, 'wrong_build') for a, b in cmd.entries],
                                skipped=[]))
            continue

        if cmd.action == 'release':
            cuts = list(cmd.entries)
            kept, released = [], []
            for e in ledger.entries:
                if e.state == 'active':
                    rem = _subtract_intervals((e.start, e.end), cuts)
                    if rem != [(e.start, e.end)]:
                        for c in cuts:
                            hit = _intersect_interval((e.start, e.end), c)
                            if hit:
                                released.append(hit)
                    for lo, hi in rem:
                        kept.append(Entry(start=lo, end=hi, claimed_at=e.claimed_at,
                                          expires_at=e.expires_at, state='active', ref='-'))
                else:
                    kept.append(e)
            ledger.entries = kept
            results.append(dict(comment_id=cmd.comment_id, login=ledger.login, action='release',
                                accepted=claims.ClaimIntervals(released).entries, rejected=[], skipped=[]))
            continue

        # action == 'claim'
        others_cuts = [
            (e.start, e.end)
            for other_key, other in state.items() if other_key != key
            for e in other.entries if e.state in ('active', 'in_pr')
        ]
        own_held = [(e.start, e.end) for e in ledger.entries if e.state in ('active', 'in_pr')]
        own_cooldown = [(e.start, e.end) for e in ledger.entries if e.state == 'cooldown']
        current_count = _held_count(ledger.entries)
        accepted, rejected, skipped = [], [], []

        for req in cmd.entries:
            # Skip already held by self.
            for c in own_held:
                hit = _intersect_interval(req, c)
                if hit:
                    skipped.append(hit)
            free = _subtract_intervals(req, own_held)
            # Reject pieces held by another contributor.
            next_free = []
            for piece in free:
                for c in others_cuts:
                    hit = _intersect_interval(piece, c)
                    if hit:
                        rejected.append((hit[0], hit[1], 'taken'))
                next_free.extend(_subtract_intervals(piece, others_cuts))
            # Reject pieces in own cooldown.
            claimable = []
            for piece in next_free:
                for c in own_cooldown:
                    hit = _intersect_interval(piece, c)
                    if hit:
                        rejected.append((hit[0], hit[1], 'cooldown'))
                claimable.extend(_subtract_intervals(piece, own_cooldown))
            # Enforce per-account cap (active + in_pr).
            for lo, hi in claimable:
                size = hi - lo
                remaining_cap = cap - current_count
                if remaining_cap <= 0:
                    rejected.append((lo, hi, 'cap'))
                elif size <= remaining_cap:
                    ledger.entries.append(Entry(start=lo, end=hi, claimed_at=now_iso,
                                                expires_at=lapse_iso, state='active', ref='-'))
                    own_held.append((lo, hi))
                    accepted.append((lo, hi))
                    current_count += size
                else:
                    split = lo + remaining_cap
                    ledger.entries.append(Entry(start=lo, end=split, claimed_at=now_iso,
                                                expires_at=lapse_iso, state='active', ref='-'))
                    own_held.append((lo, split))
                    accepted.append((lo, split))
                    rejected.append((split, hi, 'cap'))
                    current_count += remaining_cap

        results.append(dict(comment_id=cmd.comment_id, login=ledger.login, action='claim',
                            accepted=accepted, rejected=rejected, skipped=skipped))

    changed = sorted(k for k, ledger in state.items() if _canonical_snapshot(ledger) != before[k])
    return state, changed, results


def sunset_comment(deadline_iso):
    """Notice posted once on each open legacy `claim:` issue during migration to single-issue ledgers."""
    return (
        f'<!-- {SUNSET_MARKER} deadline={deadline_iso} -->\n'
        'This project is moving to **one `claim-ledger` issue per contributor** '
        '(managed by the PR bot via `./sr claim` / `./sr release`).\n\n'
        f'This legacy claim issue expires in 24 hours and will be closed automatically at `{deadline_iso}`. '
        'Any functions covered by an open non-draft PR remain protected by that PR\'s `skyrim-claim-v1` block.'
    )


def parse_sunset_deadline(comments):
    """Return the earliest valid sunset deadline timestamp found in `comments`, or None."""
    for c in comments or ():
        m = SUNSET_RE.search(c.get('body') or '')
        if not m:
            continue
        try:
            return _ts(m.group(1))
        except ValueError:
            continue
    return None


def is_ledger_issue(issue):
    """True when `issue` carries the `claim-ledger` label."""
    labels = issue.get('labels') or ()
    return any(((lbl.get('name') if isinstance(lbl, dict) else lbl) or '').casefold() == LEDGER_LABEL
               for lbl in labels)


def sunset_legacy_claims(list_comments, post_comment, close_issue, open_issues, now=None,
                         grace=CLAIM_LAPSE, dry_run=False):
    """Notify open legacy `claim:` issues with a 24-hour sunset comment, and close those past their deadline.

    Returns `{'notified': [num, ...], 'waiting': [num, ...], 'closed': [num, ...]}`.
    Skips PRs, non-claim issues, and issues already carrying the `claim-ledger` label.
    """
    ref = now or datetime.now(timezone.utc)
    deadline_iso = _iso(ref + grace)
    notified, waiting, closed = [], [], []
    for issue in open_issues or ():
        if issue.get('pull_request') or issue.get('state', 'open') != 'open':
            continue
        if not (issue.get('title') or '').startswith('claim:'):
            continue
        if is_ledger_issue(issue):
            continue
        number = issue['number']
        comments = list_comments(number)
        deadline = parse_sunset_deadline(comments)
        if deadline is None:
            if not dry_run:
                post_comment(number, sunset_comment(deadline_iso))
            notified.append(number)
        elif ref >= deadline:
            if not dry_run:
                close_issue(number, SUNSET_CLOSED_COMMENT)
            closed.append(number)
        else:
            waiting.append(number)
    return {'notified': notified, 'waiting': waiting, 'closed': closed}


def duplicate_claim_comment(ledger_number):
    return (
        f'Closed: duplicate claim issue. Use your single `claim-ledger` issue (#{ledger_number}) '
        'with `./sr claim` / `./sr release` instead.'
    )


def sync_ledgers(open_ledgers, list_new_comments, edit_issue, open_prs, matched_rvas, build_id,
                 now=None, dry_run=False):
    """Fetch new commands from each ledger issue, reconcile in memory, and rewrite only changed bodies.

    Returns `(updated_ledgers, changed_logins, command_results)`.
    """
    ref = now or datetime.now(timezone.utc)
    parsed = {}
    commands = []
    for issue in open_ledgers or ():
        if issue.get('pull_request') or not is_ledger_issue(issue):
            continue
        login = ((issue.get('user') or {}).get('login') or '').strip()
        if not login:
            continue
        led = parse_ledger(issue.get('body') or '', login=login, issue_number=issue['number'])
        parsed[login.casefold()] = led
        for c in list_new_comments(issue['number'], led.last_comment_id):
            c_login = ((c.get('user') or c.get('actor') or {}).get('login') or '').strip()
            if c_login.casefold() != login.casefold():
                continue  # only the ledger owner may submit claim/release commands for their ledger
            cmd = parse_command(c.get('body') or '', login=login,
                                created_at=c.get('created_at') or _iso(ref),
                                comment_id=c['id'])
            if cmd is not None:
                commands.append(cmd)
    updated, changed, results = reconcile(parsed, commands, open_prs, matched_rvas, build_id, now=ref)
    if not dry_run:
        for key in changed:
            led = updated[key]
            if led.issue_number is not None:
                edit_issue(led.issue_number, render_ledger(led, now=ref))
    return updated, changed, results
