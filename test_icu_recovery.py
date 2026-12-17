"""Offline tests: synthetic HTML in the portal's layout, fake portals. No network, no patient data."""
import unittest
import icu_recovery_tracker as t

HEAD = '<table id="hospDecreeReceiptTblId"><tr><th>x</th></tr>'


def rc(i, value, code="M1", when="11/27/2025 12:59:12 PM"):
    return (f'<tr class="item"><td><a>{i}</a></td><td>title</td><td>{when}</td><td>s</td><td></td><td></td>'
            f'<td>{value}</td><td>7</td><input class="STATUSID" value="{code}"></tr>')


class Fake:
    def __init__(self, name, decrees=None, receipts=None, fail=False):
        self.name, self.ok, self._d, self._r, self.fail = name, True, decrees or [], receipts or {}, fail

    def decrees(self, nid):
        if self.fail:
            raise t.Incomplete("down")
        return [dict(d) for d in self._d]

    def receipts(self, num):
        return t.parse_receipts(HEAD + self._r.get(num, "") + "</table>", num)

    def text(self, num):
        return {"description": "d"}


D = {"decree_number": "1", "decree_value": 1000.0, "value_left": 300.0, "decree_date": None}


class Tests(unittest.TestCase):
    def test_many_receipts_and_rejected(self):
        r = t.parse_receipts(HEAD + rc(1, 300) + rc(2, 400, "P") + rc(3, 999, "R1") + "</table>", "1")
        self.assertEqual(len(r), 3)
        self.assertEqual(t.reconcile_diff(1000, 300, r), 0)
        self.assertEqual(t.reconcile_diff(1000, 100, r), 200)
        self.assertEqual(t.reconcile_diff(1000, 300 - 0, r[:2] + r[2:]), 0)
        self.assertEqual(t.reconcile_diff(2000, 301, r), 0)   # rejected receipt still holding the balance
        self.assertEqual(r[0]["registered_at"], "2025-11-27T10:59:12+00:00")

    def test_empty_is_not_failure(self):
        self.assertEqual(t.parse_receipts(HEAD + "</table>", "1"), [])
        for fn, a in ((t.parse_receipts, ("<html>error</html>", "1")), (t.parse_decree_list, ("<html></html>",))):
            with self.assertRaises(t.Incomplete):
                fn(*a)

    def test_duplicate_across_accounts(self):
        ports = [Fake(n, [D], {"1": rc(5, 700)}) for n in ("new", "old")]
        dec, recs, ok, complete, err = t.scan_patient("x", ports, {})
        self.assertEqual((len(dec), len(recs), dec["1"]["portals"], dec["1"]["reconcile_diff"]), (1, 1, ["new", "old"], 0))
        self.assertFalse(err)

    def test_one_account_down(self):
        dec, recs, ok, complete, err = t.scan_patient(
            "x", [Fake("new", [D], {"1": rc(5, 700)}), Fake("old", fail=True)], {"1": {"portals": ["new", "old"]}})
        self.assertEqual(ok, {"new": True, "old": False})
        self.assertNotIn("1", complete)        # nothing may be marked removed
        self.assertTrue(err)


class ShardingTest(unittest.TestCase):
    def test_every_patient_on_exactly_one_runner(self):
        import icu_billing_tracker as icu
        ids = [f"2670226220{n:04d}" for n in range(74)] + ["2670226220" + "0003"]   # duplicate id must not double up
        for total in (1, 3, 20):
            m = icu.shard_map(ids, total)
            self.assertEqual(set(m), set(ids))
            sizes = [sum(1 for k in m.values() if k == i) for i in range(total)]
            self.assertLessEqual(max(sizes) - min(sizes), 1)


if __name__ == "__main__":
    unittest.main()
