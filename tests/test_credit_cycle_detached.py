import multiprocessing as mp
import tempfile
import unittest
from pathlib import Path

from anthropic_throttle_proxy import credit_cycle as c

B = dict(account="org", workspace="ws", grant="grant-nov-27")


def concurrent_worker(path, i, results):
    try:
        c.reserve(path, **B, attempt=f"parallel-{i}", upper_bound=30, now=10)
        results.put(True)
    except c.CreditRefusal:
        results.put(False)


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "spend.json"

    def tearDown(self):
        self.temp.cleanup()

    def init(self, cap=200):
        c.initialize(
            self.path,
            **B,
            cap=cap,
            verified_remaining=cap,
            receipt="wallet-readback",
            expires_at=100,
            now=10,
        )

    def reserve(self, attempt="a", value=60, now=10, **kw):
        c.reserve(self.path, **(B | kw), attempt=attempt, upper_bound=value, now=now)

    def test_missing_fails_closed(self):
        with self.assertRaises(c.CreditRefusal):
            self.reserve()

    def test_positive_bound_and_no_reset(self):
        self.init()
        self.reserve(value=200)
        with self.assertRaises(c.CreditRefusal):
            self.reserve("b", 1, now=99)
        with self.assertRaises(c.CreditRefusal):
            self.init()

    def test_binding(self):
        self.init()
        with self.assertRaises(c.CreditRefusal):
            self.reserve(workspace="other")

    def test_duplicate(self):
        self.init()
        self.reserve()
        with self.assertRaises(c.CreditRefusal):
            self.reserve()
        self.assertEqual(c.snapshot(self.path)["exposure"], 60)

    def test_unknown_counts(self):
        self.init()
        self.reserve(value=190)
        c.transition(self.path, attempt="a", state="unknown")
        with self.assertRaises(c.CreditRefusal):
            self.reserve("b", 11)
        self.assertEqual(c.snapshot(self.path)["remaining"], 10)

    def test_settlement(self):
        self.init()
        self.reserve(value=150)
        c.transition(self.path, attempt="a", state="settled", proof="usage", actual=20)
        self.reserve("b", 180)
        self.assertEqual(c.snapshot(self.path)["remaining"], 0)

    def test_terminal_replay(self):
        self.init()
        self.reserve()
        args = dict(attempt="a", state="settled", proof="usage", actual=20)
        c.transition(self.path, **args)
        c.transition(self.path, **args)
        self.assertEqual(c.snapshot(self.path)["exposure"], 20)
        with self.assertRaises(c.CreditRefusal):
            c.transition(self.path, **(args | {"actual": 21}))

    def test_missing_proof(self):
        self.init()
        self.reserve()
        with self.assertRaises(c.CreditRefusal):
            c.transition(self.path, attempt="a", state="proven_unsent")
        self.assertEqual(c.snapshot(self.path)["exposure"], 60)

    def test_proven_unsent_no_replay(self):
        self.init()
        self.reserve()
        c.transition(self.path, attempt="a", state="proven_unsent", proof="proof")
        self.assertEqual(c.snapshot(self.path)["exposure"], 0)
        with self.assertRaises(c.CreditRefusal):
            self.reserve()

    def test_overrun_blocks(self):
        self.init()
        self.reserve(value=10)
        c.transition(self.path, attempt="a", state="settled", proof="usage", actual=11)
        self.assertTrue(c.snapshot(self.path)["blocked"])
        with self.assertRaises(c.CreditRefusal):
            self.reserve("b", 1)

    def test_corruption_preserved(self):
        self.init()
        self.path.write_text("{bad")
        with self.assertRaises(c.CreditRefusal):
            self.reserve()
        self.assertEqual(self.path.read_text(), "{bad")

    def test_expiry(self):
        self.init()
        with self.assertRaises(c.CreditRefusal):
            self.reserve(now=100)

    def test_invalid_amounts(self):
        self.init()
        for amount in [0, -1, 1.5, True, float("inf")]:
            with self.assertRaises(c.CreditRefusal):
                self.reserve(value=amount)

    def test_insufficient_wallet(self):
        with self.assertRaises(c.CreditRefusal):
            c.initialize(
                self.path, **B, cap=200, verified_remaining=199, receipt="r", expires_at=100, now=10
            )

    def test_maximum_authorized_cap(self):
        with self.assertRaises(c.CreditRefusal):
            c.initialize(
                self.path,
                **B,
                cap=200_000_001,
                verified_remaining=300_000_000,
                receipt="r",
                expires_at=100,
                now=10,
            )

    def test_concurrent_atomic_reservation(self):
        self.init()
        ctx = mp.get_context("spawn")
        q = ctx.Queue()
        ps = [ctx.Process(target=concurrent_worker, args=(self.path, i, q)) for i in range(12)]
        for p in ps:
            p.start()
        for p in ps:
            p.join(10)
            self.assertEqual(p.exitcode, 0)
        self.assertEqual(sum(q.get(timeout=2) for _ in ps), 6)
        self.assertEqual(c.snapshot(self.path)["exposure"], 180)


if __name__ == "__main__":
    unittest.main()
