"""Three isolated durable voters. These tests never contact the production mesh."""
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
from api_grants import Grant, Voter, Quorum, NoQuorum, ConflictingTurn


class GrantTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.paths = [Path(folder.name) / f'{i}.sqlite' for i in range(3)]
        self.voters = [Voter(name, path) for name, path in zip(('deemac','lamac','win-mac'), self.paths)]
        self.full = Quorum(self.voters)
        self.turn = Grant('alice','thread','key','fingerprint','turn-A','lamac')

    def test_retries_race_and_restart(self):
        other = Grant('alice','thread','key','fingerprint','turn-B','win-mac')
        b = threading.Barrier(2)
        def acquire(pair):
            claim, peers = pair
            b.wait()
            try:
                return Quorum(peers).acquire(claim)
            except (ConflictingTurn,NoQuorum):
                return None
        with ThreadPoolExecutor(2) as executor:
            outcomes = list(executor.map(acquire, [(self.turn,self.voters[:2]),(other,self.voters[1:])]))
        owners = [x for x in outcomes if x]
        self.assertTrue(owners)
        self.assertEqual(len(set(owners)),1)
        winner = owners[0]
        reopened = Quorum([Voter(v.name,p) for v,p in zip(self.voters,self.paths)])
        self.assertEqual(reopened.acquire(other),winner)
        self.assertEqual(reopened.acquire(self.turn),winner)
        self.assertTrue(reopened.confirm(winner))
        self.assertFalse(reopened.confirm(other if winner==self.turn else self.turn))

    def test_minority_and_duplicate_peer_cannot_grant(self):
        with self.assertRaises(NoQuorum):
            Quorum(self.voters[:1]).acquire(self.turn)
        with self.assertRaises(ValueError):
            Quorum([self.voters[0], self.voters[0]])
        with self.assertRaises(ValueError):
            Voter('lamac',self.paths[0])

    def test_compare_and_release_rejects_partial_or_stale_completion(self):
        self.full.acquire(self.turn)
        retry = Grant('alice','thread','next','new','turn-B','win-mac')
        with self.assertRaises(ConflictingTurn):
            self.full.acquire(retry)
        with self.assertRaises(ValueError):
            self.full.finish(self.turn,'verifying_delivery')
        with self.assertRaises(NoQuorum):
            Quorum(self.voters[1:2]).finish(self.turn,'completed')
        self.assertTrue(self.full.confirm(self.turn))
        Quorum(self.voters[:2]).finish(self.turn,'completed')
        self.assertFalse(self.full.confirm(self.turn))
        self.assertEqual(self.full.acquire(retry),retry)
        self.full.finish(self.turn,'completed')
        self.assertTrue(self.full.confirm(retry))
        self.assertEqual(self.full.acquire(self.turn),self.turn)
        self.assertFalse(self.full.confirm(self.turn))
        self.assertTrue(self.full.confirm(retry))

    def test_scope_and_conflicting_payload(self):
        self.full.acquire(self.turn)
        with self.assertRaises(ConflictingTurn):
            self.full.acquire(Grant('alice','thread','key','changed','new','deemac'))
        other = Grant('bob','thread','key','changed','new','deemac')
        self.assertEqual(self.full.acquire(other),other)
        self.assertTrue(self.full.confirm(other))
        self.assertTrue(self.full.confirm(self.turn))

    def test_single_use_dispatch_and_no_takeover_after_unknown(self):
        grant = self.full.acquire(self.turn)
        with ThreadPoolExecutor(4) as executor:
            started = list(executor.map(lambda _: self.full.start(grant), range(4)))
        self.assertEqual(started.count(True),1)
        self.assertFalse(Quorum(self.voters[1:]).start(grant))
        self.assertFalse(self.full.start(grant))
        self.assertFalse(self.full.start(Grant('alice','thread','key','fingerprint','turn-A','win-mac')))
        self.assertFalse(Quorum(self.voters[:1]).confirm(grant))
        with self.assertRaises(ConflictingTurn):
            self.full.acquire(Grant('alice','thread','new','fp','turn-C','win-mac'))

    def test_late_votes_cannot_reopen_a_retired_turn(self):
        pair = Quorum(self.voters[:2])
        grant = pair.acquire(self.turn)
        pair.finish(grant,'cancelled')
        self.assertEqual(self.full.acquire(self.turn),grant)
        self.assertFalse(self.full.start(grant))
        self.assertFalse(self.full.confirm(grant))
