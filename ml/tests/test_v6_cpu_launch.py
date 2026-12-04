import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from serve.v6_cpu import checkpoint_for_model


class CheckpointNames(unittest.TestCase):
    def test_exact_projection_names_for_older_runtime(self):
        prefix = 'encoder.layer.0.attention.'
        checkpoint = {prefix + 'q_proj.weight': 1, prefix + 'o_proj.bias': 2, 'layernorm.weight': 3}
        expected = {prefix + 'attention.query.weight': 1, prefix + 'output.dense.bias': 2, 'layernorm.weight': 3}
        self.assertEqual(checkpoint_for_model(checkpoint, expected), expected)
        self.assertEqual(checkpoint_for_model(checkpoint, checkpoint), checkpoint)

    def test_does_not_accept_ambiguous_checkpoint(self):
        prefix = 'encoder.layer.0.attention.'
        with self.assertRaises(ValueError):
            checkpoint_for_model({prefix + 'q_proj.weight': 1, prefix + 'attention.query.weight': 2},
                                 {prefix + 'attention.query.weight'})
