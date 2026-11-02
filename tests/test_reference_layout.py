"""排列以完整可见的图片面积为目标，不只是固定方阵。"""
import math
from pathlib import Path
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reference_layout import pack_for_viewport


def extents(sizes, positions):
    return max(x+w for (x,y),(w,h) in zip(positions,sizes)), max(y+h for (x,y),(w,h) in zip(positions,sizes))


def old_grid(sizes):
    columns = math.ceil(math.sqrt(len(sizes)))
    positions = []
    x = y = height = 0
    for i,(w,h) in enumerate(sizes):
        if i and i % columns == 0:
            x = 0
            y += height+24
            height = 0
        positions.append((x,y))
        x += w+24
        height = max(height,h)
    return positions


class LayoutTests(unittest.TestCase):
    def assert_separate(self, sizes, positions):
        self.assertEqual(len(positions),len(sizes))
        for i,((x,y),(w,h)) in enumerate(zip(positions,sizes)):
            self.assertTrue(math.isfinite(x) and math.isfinite(y))
            for j in range(i):
                a,b=positions[j];c,d=sizes[j]
                self.assertTrue(x+w<=a+1e-7 or a+c<=x+1e-7 or y+h<=b+1e-7 or b+d<=y+1e-7)

    def test_six_landscapes_in_portrait_window_gain_over_double_visible_area(self):
        sizes=[(400,225)]*6
        viewport=(800,1070)
        positions=pack_for_viewport(sizes,viewport)
        self.assertEqual(len(set(x for x,y in positions)),2)
        self.assertEqual(len(set(y for x,y in positions)),3)
        old=extents(sizes,old_grid(sizes));new=extents(sizes,positions)
        old_zoom=min(viewport[0]/old[0],viewport[1]/old[1])
        new_zoom=min(viewport[0]/new[0],viewport[1]/new[1])
        self.assertGreater((new_zoom/old_zoom)**2,2.2)

    def test_wide_and_tall_viewports_choose_different_layouts(self):
        sizes=[(400,225)]*6
        tall=pack_for_viewport(sizes,(800,1070))
        wide=pack_for_viewport(sizes,(1600,650))
        self.assertNotEqual(tall,wide)
        self.assertEqual(len(set(x for x,y in wide)),3)

    def test_mixed_sizes_no_overlap_and_never_worse_than_old_grid(self):
        rng=random.Random(87)
        for n in (2,7,16,45,130):
            sizes=[(rng.uniform(20,800),rng.uniform(20,1000)) for _ in range(n)]
            for viewport in ((800,1070),(1600,650),(900,900)):
                with self.subTest(n=n,viewport=viewport):
                    positions=pack_for_viewport(sizes,viewport)
                    self.assert_separate(sizes,positions)
                    old=extents(sizes,old_grid(sizes));new=extents(sizes,positions)
                    self.assertGreaterEqual(min(viewport[0]/new[0],viewport[1]/new[1])+1e-9,
                                            min(viewport[0]/old[0],viewport[1]/old[1]))

    def test_empty_single_invalid_and_repeat(self):
        self.assertEqual(pack_for_viewport([], (100,100)),[])
        self.assertEqual(pack_for_viewport([(20,50)], (100,100)),[(0,0)])
        sizes=[(20,90),(80,40),(100,20),(50,60)]
        self.assertEqual(pack_for_viewport(sizes,(100,180)),pack_for_viewport(sizes,(100,180)))
        for dimensions in ([(0,50)],[(float('nan'),10)]):
            with self.assertRaises(ValueError): pack_for_viewport(dimensions,(100,100))

    def test_thousand_items_remain_finite_and_separate(self):
        sizes=[(100+(i%7)*31,60+(i%11)*23) for i in range(1000)]
        self.assert_separate(sizes,pack_for_viewport(sizes,(900,1100)))


if __name__ == '__main__':
    unittest.main()
