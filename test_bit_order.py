"""双比特探针位序回归测试。仅需 NumPy，无需连接量子云。"""
import unittest

import numpy as np

import checkup_utils as CU
from chip_checkup import score


def sequence(names):
    return [(CU.THETA, CU.PHI[name], name) for name in names.split()]


class BitOrderTest(unittest.TestCase):
    def test_asymmetric_cz_probe(self):
        # 六层 CZ 探针，按 (seq0, seq1) 排列的理想概率为 [2, 4, 1, 1]/8。
        a = sequence('sqrtX sqrtY sqrtX sqrtY sqrtX sqrtY')
        b = sequence('sqrtX sqrtW sqrtX sqrtY sqrtW sqrtX')
        np.testing.assert_allclose(CU.ideal_2q(a, b), [0.25, 0.5, 0.125, 0.125])

        # uniqc 的串为 c[1]c[0]。交换逻辑序列会交换 01 和 10，仅换物理落点则不会。
        for first, second, counts in [
            (a, b, {'00': 2, '01': 1, '10': 4, '11': 1}),
            (b, a, {'00': 2, '01': 4, '10': 1, '11': 1}),
        ]:
            for mapping in [{'0': 7, '1': 12}, {'0': 12, '1': 7}]:
                with self.subTest(counts=counts, mapping=mapping):
                    meta = {'kind': 'cz', 'edge': [7, 12], 'm': 6,
                            'p_exp': CU.ideal_2q(first, second).tolist(), 'cbit': mapping}
                    row, = score([meta], [counts])
                    self.assertEqual(row['数值'], 1.0)
                    self.assertEqual(row['判定'], '✅')


if __name__ == '__main__':
    unittest.main()
