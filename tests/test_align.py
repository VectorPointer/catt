import unittest

import numpy

from catt import align

RATE, PART = align.RATE, align.PART


class TestAlign(unittest.TestCase):
    def setUp(self):
        self.random = numpy.random.default_rng(1)
        self.song = self.noise(60)

    def noise(self, seconds):
        return self.random.normal(0, 3000, seconds * RATE).astype("float32")

    def part(self, start, end):
        return self.song[start * RATE : end * RATE]

    def test_scenes_before_and_in_the_middle(self):
        video = numpy.concatenate(
            [self.noise(7), self.part(0, 30), self.noise(12), self.part(30, 60)]
        )
        self.assertEqual(align.compare(video, self.song), [7, 7, 7, 19, 19, 19])

    def test_another_song(self):
        self.assertIsNone(align.compare(self.noise(80), self.song))
        self.assertIsNone(align.compare(self.noise(5), self.song))

    def test_someone_talks_over_it(self):
        video = numpy.concatenate([self.noise(5), self.song])
        video[25 * RATE : 35 * RATE] = self.noise(10)
        self.assertEqual(align.compare(video, self.song), [5] * 6)

    def test_a_cut_part(self):
        video = numpy.concatenate([self.part(0, 30), self.part(40, 60)])
        self.assertEqual(align.compare(video, self.song), [0, 0, 0, None, -10, -10])

    def test_choruses_are_not_confused(self):
        table = [{5: 0.9}, {5: 0.9, -30: 0.95}, {5: 0.9, 60: 0.95}, {5: 0.9}]
        self.assertEqual(align._in_order(table), [5, 5, 5, 5])


if __name__ == "__main__":
    unittest.main()
