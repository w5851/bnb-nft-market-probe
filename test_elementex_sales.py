import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import chainlib as cl
import elementex_sales as ex
import build_dataset as dataset


class FakeRpc:
    def __init__(self, *, head=100000, fail=None, oldest=True, wrong_chain=False, malformed=False):
        self.head = head
        self.fail = fail
        self.oldest = oldest
        self.wrong_chain = wrong_chain
        self.malformed = malformed
        self.ranges = []

    def chain_id(self):
        return 1 if self.wrong_chain else cl.CHAIN_ID_BSC

    def block_number(self):
        return self.head

    def call(self, method, params):
        assert method == "eth_getLogs"
        f = params[0]
        first, last = int(f["fromBlock"], 16), int(f["toBlock"], 16)
        if f["address"] == cl.USDT_BSC:
            if self.fail == "probe":
                raise cl.RpcError("HTTP Error 403: secret-url")
            return [{"address": cl.USDT_BSC, "blockNumber": hex(first)}] if self.oldest else []
        self.ranges.append((first, last))
        if self.fail == len(self.ranges):
            raise cl.RpcError("HTTP Error 429: secret-url")
        if self.malformed:
            return None
        return []


class DatasetRPC(unittest.TestCase):
    def fetch(self, configured, public, blocks=45000, chunk=10000):
        with patch.dict(os.environ, {"BNB_RPC_URL": "https://example.invalid/private-key"}), patch.object(cl, "BnbRpc", side_effect=[configured, public]) as factory:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as logs:
                result = ex.fetch_fills(blocks, chunk)
            self.assertNotIn("private-key", logs.getvalue())
            self.assertNotIn("secret-url", logs.getvalue())
            self.assertTrue(all(x.kwargs["rounds"] == 1 for x in factory.call_args_list))
        return result

    def test_configured_complete_window(self):
        rpc = FakeRpc()
        h, actual, rows, source, coverage = self.fetch(rpc, FakeRpc())
        self.assertEqual((h, actual, rows, source, coverage), (100000, rpc, [], "configured RPC", 45000))
        self.assertEqual(rpc.ranges, [(90001, 100000), (80001, 90000), (70001, 80000), (60001, 70000), (55001, 60000)])

    def test_public_fallback_caps_and_chunks(self):
        configured, public = FakeRpc(fail="probe"), FakeRpc()
        h, rpc, rows, source, coverage = self.fetch(configured, public)
        self.assertEqual((h, rpc, source, coverage), (100000, public, "PublicNode", 4000))
        self.assertEqual(public.ranges, [(99001, 100000), (98001, 99000), (97001, 98000), (96001, 97000)])

    def test_partial_failed_source_never_published(self):
        first, second = FakeRpc(fail=2), FakeRpc(fail=2)
        h, rpc, rows, reason, coverage = self.fetch(first, second)
        self.assertIsNone(h)
        self.assertIsNone(rpc)
        self.assertEqual((rows, coverage), ([], 0))
        self.assertIn("HTTP 429", reason)
        self.assertEqual(len(first.ranges), 2)
        self.assertEqual(len(second.ranges), 2)
        self.assertNotIn("secret-url", reason)

    def test_empty_history_or_wrong_chain_rejected(self):
        h, rpc, rows, reason, coverage = self.fetch(FakeRpc(oldest=False), FakeRpc(wrong_chain=True))
        self.assertIsNone(h)
        self.assertEqual(coverage, 0)
        self.assertIn("log-history probe", reason)

    def test_missing_result_not_empty_sample(self):
        h, _, _, _, coverage = self.fetch(FakeRpc(malformed=True), FakeRpc(malformed=True))
        self.assertIsNone(h)
        self.assertEqual(coverage, 0)

    def test_requested_smaller_window(self):
        _, _, _, _, coverage = self.fetch(FakeRpc(fail="probe"), FakeRpc(), blocks=123)
        self.assertEqual(coverage, 123)

    def test_real_window_json_and_dataset_provenance(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sample.json"
            with patch.object(ex, "fetch_fills", return_value=(100000, None, [], "PublicNode", 4000)), patch("sys.argv", ["elementex_sales.py", "--blocks", "45000", "--json-out", str(path)]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ex.main(), 0)
            sample = json.loads(path.read_text())
            self.assertEqual((sample["from_block"], sample["head"], sample["window_blocks"], sample["requested_window_blocks"]), (96001, 100000, 4000, 45000))
            with patch("sys.argv", ["build_dataset.py", "--input", str(path), "--data-dir", d]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(dataset.main(), 0)
            index = json.loads((Path(d) / "index.json").read_text())
            self.assertEqual(index["last_sample"]["window_blocks"], 4000)
            self.assertEqual(index["last_sample"]["source"], "PublicNode")

    def test_failure_writes_no_sample(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sample.json"
            with patch.object(ex, "fetch_fills", return_value=(None, None, [], "HTTP 403", 0)), patch("sys.argv", ["elementex_sales.py", "--json-out", str(path)]), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ex.main(), 1)
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
