import copy
import unittest

from intervals import merge_intervals


class IntervalTests(unittest.TestCase):
    def test_examples(self):
        cases = [
            ([], []),
            ((), []),
            ([(1, 2)], [(1, 2)]),
            ([(5, 7), (1, 3)], [(1, 3), (5, 7)]),
            ([(1, 3), (3, 5)], [(1, 5)]),
            ([(1, 10), (2, 3)], [(1, 10)]),
            ([(1, 2), (1, 2)], [(1, 2)]),
            ([(-5, -2), (-3, 0), (1, 1)], [(-5, 0), (1, 1)]),
            ([[5, 5], [1, 2], [2, 6]], [(1, 6)]),
            (((0, 0), (1, 1)), [(0, 0), (1, 1)]),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                before = copy.deepcopy(value)
                actual = merge_intervals(value)
                self.assertEqual(actual, expected)
                self.assertIsInstance(actual, list)
                self.assertTrue(all(isinstance(pair, tuple) for pair in actual))
                self.assertEqual(value, before)

    def test_invalid(self):
        cases = [None, "12", {1, 2}, [None], [(1,)], [(1, 2, 3)], [(2, 1)], [(True, 2)], [(0, False)], [(1.0, 2)], [("1", 2)], ["12"]]
        for value in cases:
            with self.subTest(value=repr(value)):
                with self.assertRaises(ValueError):
                    merge_intervals(value)

    def test_small_domain(self):
        pairs = [(a, b) for a in range(-2, 3) for b in range(a, 3)]
        for first in pairs:
            for second in pairs:
                with self.subTest(first=first, second=second):
                    left, right = sorted([first, second])
                    expected = [(left[0], max(left[1], right[1]))] if right[0] <= left[1] else [left, right]
                    self.assertEqual(merge_intervals([first, second]), expected)
