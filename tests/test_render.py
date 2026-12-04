import unittest
from typing import cast
import numpy as np
from lsv2.render import FORMULA, latex, levels, parse, render

class RenderTest(unittest.TestCase):
    def test_synthetic_ranges(self) -> None:
        # by hand: floor(255 - 256 r / 75), clamped to [0, 255]; r < 0 (no return) -> 0
        r = np.array([-1.0, 0.0, 37.5, 74.995, 75.0, 100.0, 0.29, 0.30], dtype=np.float32)
        self.assertEqual(render(r).tolist(), [0, 255, 127, 0, 0, 0, 254, 253])

    def test_shape_and_dtype(self) -> None:
        v = render(np.full((64, 2650), 10.0, dtype=np.float32))
        self.assertEqual((v.shape, v.dtype), ((64, 2650), np.uint8))
        self.assertEqual(int(cast(np.uint8, v[0, 0])), int(255 - 10 * 256 / 75))   # floor: 220, not 221

    def test_matches_plain_numpy_on_a_dense_sample(self) -> None:
        r = np.random.default_rng(0).uniform(-2, 80, 1_000_000).astype(np.float32)
        plain = np.where(r < 0, 0, np.clip(np.floor(np.float32(255) - np.float32(256) * r / np.float32(75)), 0, 255))
        np.testing.assert_array_equal(render(r), plain.astype(np.uint8))

    def test_latex_is_the_formula(self) -> None:
        tex = latex(FORMULA)
        self.assertIn(r"\dfrac{256\,r}{75}", tex); self.assertIn(r"\begin{cases}", tex); self.assertTrue(tex.startswith("g = "))

    def test_thresholds(self) -> None:
        found = levels(FORMULA)
        assert found is not None
        self.assertEqual((found[0][0], found[-1][0], len(found)), (255, 0, 256))
        self.assertAlmostEqual(found[-1][1], 254 * 75 / 256, places=4)   # g = 0 from 74.414 m

    def test_language_refuses_what_it_cannot_typeset(self) -> None:
        for bad in ("g = sin(r)", "g = r[0]", "g = 0 < r < 1", "g = s"):
            with self.assertRaises(ValueError): _ = parse(f"input r: x\noutput g: y\n{bad}")

if __name__ == "__main__": unittest.main()
