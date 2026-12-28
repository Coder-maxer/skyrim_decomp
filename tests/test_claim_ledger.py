"""Unit tests for tools/claim_ledger.py (single canonical claim ledger per contributor)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import claim_ledger as cl  # noqa: E402

BUILD = 'sse-steam-1-7-104'
T0 = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.isoformat().replace('+00:00', 'Z')


def ledger(login, entries=(), last_comment_id=0):
    return cl.Ledger(login=login, build_id=BUILD, entries=list(entries), issue_number=1,
                     last_comment_id=last_comment_id)


def pr(number, login, rvas, draft=False, state='open'):
    body = f'Claim: #1\n\n```text\nskyrim-claim-v1 {BUILD}\n' + '\n'.join(f'0x{r:x}' for r in rvas) + '\n```\n'
    return dict(number=number, state=state, draft=draft, user=dict(login=login), body=body)


class ClaimLedgerTests(unittest.TestCase):
    def test_ledger_round_trip(self):
        src = ledger('Alice', [
            cl.Entry(0x1000, 0x1001, iso(T0), iso(T0 + timedelta(hours=24)), 'active', '-'),
            cl.Entry(0x2000, 0x2010, iso(T0), iso(T0), 'in_pr', '#4071'),
            cl.Entry(0x3000, 0x3005, iso(T0 - timedelta(hours=25)), iso(T0 + timedelta(hours=23)), 'cooldown', '-'),
        ], last_comment_id=42)
        parsed = cl.parse_ledger(cl.render_ledger(src, now=T0), login='Alice', issue_number=1)
        self.assertEqual(parsed.build_id, BUILD)
        self.assertEqual(parsed.last_comment_id, 42)
        self.assertEqual(parsed.entries, src.entries)

    def test_command_round_trip_and_non_command(self):
        body = cl.render_command('claim', BUILD, [(0x1000, 0x1001), (0x1001, 0x1002), (0x2000, 0x2010)])
        cmd = cl.parse_command(body, 'alice', iso(T0), 9)
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd.action, 'claim')
        self.assertEqual(cmd.entries, ((0x1000, 0x1002), (0x2000, 0x2010)))
        self.assertIsNone(cl.parse_command('Still active.', 'alice', iso(T0), 10))

    def test_oldest_command_wins_cross_author_conflict(self):
        ledgers = {'alice': ledger('alice'), 'bob': ledger('bob')}
        cmds = [
            cl.Command('claim', BUILD, ((0x1000, 0x1005),), 'bob', iso(T0 + timedelta(seconds=10)), 2),
            cl.Command('claim', BUILD, ((0x1000, 0x1003),), 'alice', iso(T0), 1),
        ]
        updated, changed, results = cl.reconcile(ledgers, cmds, [], [], BUILD, now=T0)
        self.assertEqual(sorted(changed), ['alice', 'bob'])
        self.assertEqual([(e.start, e.end) for e in updated['alice'].entries], [(0x1000, 0x1003)])
        self.assertEqual([(e.start, e.end) for e in updated['bob'].entries], [(0x1003, 0x1005)])
        bob_res = next(r for r in results if r['login'] == 'bob')
        self.assertEqual(bob_res['rejected'], [(0x1000, 0x1003, 'taken')])

    def test_active_expires_to_cooldown_and_blocks_only_same_author(self):
        old = cl.Entry(0x1000, 0x1002, iso(T0 - timedelta(hours=25)), iso(T0 - timedelta(hours=1)), 'active')
        ledgers = {'alice': ledger('alice', [old]), 'bob': ledger('bob')}
        cmds = [
            cl.Command('claim', BUILD, ((0x1000, 0x1001),), 'alice', iso(T0), 1),
            cl.Command('claim', BUILD, ((0x1001, 0x1002),), 'bob', iso(T0 + timedelta(seconds=1)), 2),
        ]
        updated, _, results = cl.reconcile(ledgers, cmds, [], [], BUILD, now=T0)
        alice_res = next(r for r in results if r['login'] == 'alice')
        self.assertEqual(alice_res['rejected'], [(0x1000, 0x1001, 'cooldown')])
        self.assertEqual([(e.start, e.end, e.state) for e in updated['bob'].entries], [(0x1001, 0x1002, 'active')])

    def test_open_pr_holds_only_its_own_rvas_and_does_not_extend_others(self):
        old_exp = iso(T0 - timedelta(minutes=1))
        ledgers = {'alice': ledger('alice', [
            cl.Entry(0x1000, 0x1003, iso(T0 - timedelta(hours=25)), old_exp, 'active'),
        ])}
        updated, _, _ = cl.reconcile(ledgers, [], [pr(4071, 'alice', [0x1001])], [], BUILD, now=T0)
        states = {(e.start, e.end): e.state for e in updated['alice'].entries}
        self.assertEqual(states, {
            (0x1001, 0x1002): 'in_pr',
            (0x1000, 0x1001): 'cooldown',
            (0x1002, 0x1003): 'cooldown',
        })

    def test_cap_splits_claim_at_1000_and_counts_in_pr(self):
        ledgers = {'alice': ledger('alice', [
            cl.Entry(0x1000, 0x1000 + 998, iso(T0), iso(T0), 'in_pr', '#1'),
        ])}
        cmds = [cl.Command('claim', BUILD, ((0x5000, 0x5005),), 'alice', iso(T0), 1)]
        updated, _, results = cl.reconcile(ledgers, cmds, [pr(1, 'alice', range(0x1000, 0x1000 + 998))], [], BUILD,
                                           now=T0)
        self.assertEqual(results[0]['accepted'], [(0x5000, 0x5002)])
        self.assertEqual(results[0]['rejected'], [(0x5002, 0x5005, 'cap')])
        self.assertEqual(cl._held_count(updated['alice'].entries), 1000)

    def test_voluntary_release_frees_immediately_and_matched_drops(self):
        ledgers = {'alice': ledger('alice', [
            cl.Entry(0x1000, 0x1005, iso(T0), iso(T0 + timedelta(hours=24)), 'active'),
        ])}
        cmds = [cl.Command('release', BUILD, ((0x1001, 0x1003),), 'alice', iso(T0), 1)]
        updated, _, results = cl.reconcile(ledgers, cmds, [], [0x1000], BUILD, now=T0)
        self.assertEqual([(e.start, e.end, e.state) for e in updated['alice'].entries], [(0x1003, 0x1005, 'active')])
        self.assertEqual(results[0]['accepted'], [(0x1001, 0x1003)])

    def test_sunset_legacy_claims_notifies_waits_then_closes(self):
        legacy = {'number': 10, 'state': 'open', 'title': 'claim: sse 0x1000 (1 functions)', 'labels': []}
        new_ledger = {'number': 11, 'state': 'open', 'title': 'claim: @alice',
                      'labels': [{'name': cl.LEDGER_LABEL}]}
        non_claim = {'number': 12, 'state': 'open', 'title': 'question: hi', 'labels': []}
        comments, closed = {}, []

        def list_comments(num):
            return comments.get(num, [])

        def post_comment(num, body):
            comments.setdefault(num, []).append({'body': body})

        def close_issue(num, body):
            closed.append((num, body))

        r1 = cl.sunset_legacy_claims(list_comments, post_comment, close_issue,
                                     [legacy, new_ledger, non_claim], now=T0)
        self.assertEqual(r1, {'notified': [10], 'waiting': [], 'closed': []})
        self.assertEqual(closed, [])
        self.assertIn(cl.SUNSET_MARKER, comments[10][0]['body'])

        r2 = cl.sunset_legacy_claims(list_comments, post_comment, close_issue,
                                     [legacy, new_ledger, non_claim], now=T0 + timedelta(hours=23))
        self.assertEqual(r2, {'notified': [], 'waiting': [10], 'closed': []})
        self.assertEqual(closed, [])

        r3 = cl.sunset_legacy_claims(list_comments, post_comment, close_issue,
                                     [legacy, new_ledger, non_claim], now=T0 + timedelta(hours=24))
        self.assertEqual(r3, {'notified': [], 'waiting': [], 'closed': [10]})
        self.assertEqual(closed, [(10, cl.SUNSET_CLOSED_COMMENT)])

    def test_sync_ledgers_ignores_non_owner_commands_and_edits_only_changed(self):
        alice_issue = {
            'number': 100, 'state': 'open', 'title': 'claim: @alice',
            'labels': [{'name': cl.LEDGER_LABEL}], 'user': {'login': 'alice'},
            'body': cl.render_ledger(ledger('alice'), now=T0),
        }
        bob_issue = {
            'number': 101, 'state': 'open', 'title': 'claim: @bob',
            'labels': [{'name': cl.LEDGER_LABEL}], 'user': {'login': 'bob'},
            'body': cl.render_ledger(ledger('bob'), now=T0),
        }
        edited = {}

        def list_new(num, _last_id):
            if num == 100:
                return [
                    {'id': 1, 'user': {'login': 'stranger'}, 'created_at': iso(T0),
                     'body': cl.render_command('claim', BUILD, [(0x1000, 0x1001)])},
                    {'id': 2, 'user': {'login': 'alice'}, 'created_at': iso(T0),
                     'body': cl.render_command('claim', BUILD, [(0x2000, 0x2002)])},
                ]
            return []

        updated, changed, results = cl.sync_ledgers(
            [alice_issue, bob_issue], list_new, lambda n, b: edited.__setitem__(n, b),
            open_prs=[], matched_rvas=[], build_id=BUILD, now=T0,
        )
        self.assertEqual(changed, ['alice'])
        self.assertEqual(list(edited.keys()), [100])
        self.assertEqual([(e.start, e.end) for e in updated['alice'].entries], [(0x2000, 0x2002)])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['login'], 'alice')


if __name__ == '__main__':
    unittest.main()
