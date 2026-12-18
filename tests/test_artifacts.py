import unittest

from quant_engine.artifacts import BUNDLED_PATH, BUNDLED_SHA256, read_artifact


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.source = BUNDLED_PATH.read_bytes()

    def test_reads_exact_export_metadata(self):
        artifact = read_artifact(self.source)
        self.assertEqual(artifact.sha256, BUNDLED_SHA256)
        self.assertEqual(artifact.portfolio_id, "p_e8c496f237fcec520c91")
        self.assertEqual(len(artifact.metadata["PORTFOLIO_TREE"]["children"]), 5)
        self.assertTrue(artifact.metadata["VERIFICATION"]["passed"])
        graph = artifact.metadata["EDGE_GRAPH"]
        self.assertEqual(sum(node["timeframe"] is not None for node in graph["nodes"].values()), 9)
        self.assertEqual(sum(node["operator"] == "or" for node in graph["nodes"].values()), 4)
        self.assertEqual(sum(node["operator"] == "vote" for node in graph["nodes"].values()), 1)
        self.assertEqual(sum(node["uses"] > 1 for node in graph["nodes"].values()), 1)
        self.assertEqual(len(graph["nodes"]) - len(graph["dispatch"]), 2)

    def test_metadata_extraction_does_not_run_module(self):
        artifact = read_artifact(self.source + b"\nraise RuntimeError('module executed')\n")
        self.assertNotEqual(artifact.sha256, BUNDLED_SHA256)
        self.assertEqual(artifact.portfolio_id, "p_e8c496f237fcec520c91")

    def test_rejects_computed_and_duplicate_metadata(self):
        for tail in (b"\nFROZEN_PLAN = get_plan()\n", b"\nFROZEN_PLAN = json.loads('{}')\n"):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                read_artifact(self.source + tail)
