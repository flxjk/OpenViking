"""Unit tests for deterministic local Okapi BM25 keyword search in LocalCollection."""

import json
import unittest

from openviking.storage.vectordb.collection.local_collection import LocalCollection


class _FakeMeta:
    primary_key = "id"
    fields_dict = {"id": {}, "uri": {}, "abstract": {}, "content": {}, "account_id": {}}


class _FakeStoreMgr:
    def __init__(self, rows):
        self._rows = rows

    def iter_all_cands_fields(self):
        for label, fields in self._rows.items():
            yield label, json.dumps(fields)

    def fetch_cands_fields(self, labels):
        return [json.dumps(self._rows[lbl]) if lbl in self._rows else None for lbl in labels]


class _FakeIndex:
    def __init__(self, allowed_labels):
        self._allowed = allowed_labels

    def search(self, dense_vector, limit, filters, sparse_terms, sparse_values):
        return list(self._allowed)[:limit], [0.0] * min(len(self._allowed), limit)


class _FakeIndexes:
    def __init__(self, idx):
        self._idx = idx

    def get(self, name):
        return self._idx


def _make_collection(rows, allowed_labels=None):
    coll = object.__new__(LocalCollection)
    coll.meta = _FakeMeta()
    coll.store_mgr = _FakeStoreMgr(rows)
    coll.indexes = _FakeIndexes(
        _FakeIndex(allowed_labels if allowed_labels is not None else list(rows.keys()))
    )
    return coll


class LocalBm25KeywordsTest(unittest.TestCase):
    def test_local_bm25_exact_identifier_ranks_first(self):
        rows = {
            1: {
                "id": "doc-1",
                "uri": "viking://resources/a.md",
                "abstract": "General overview of OpenViking service configuration",
                "content": "service overview and storage architecture",
                "account_id": "default",
            },
            2: {
                "id": "doc-2",
                "uri": "viking://resources/b.md",
                "abstract": "Defines Core.Service.OpenViking deterministic golden contract",
                "content": "Exact symbol Core.Service.OpenViking and sha 320fe3355a273bf9",
                "account_id": "default",
            },
            3: {
                "id": "doc-3",
                "uri": "viking://resources/c.md",
                "abstract": "Unrelated topic about apples and oranges",
                "content": "fruit catalog",
                "account_id": "default",
            },
        }
        coll = _make_collection(rows)
        res = coll.search_by_keywords("default", query="Core.Service.OpenViking", limit=5)
        self.assertGreaterEqual(len(res.data), 1)
        self.assertEqual(res.data[0].id, "doc-2")
        self.assertGreater(res.data[0].score, 2.0)

        sha_res = coll.search_by_keywords("default", query="320fe3355a273bf9", limit=5)
        self.assertEqual(len(sha_res.data), 1)
        self.assertEqual(sha_res.data[0].id, "doc-2")

    def test_local_bm25_enforces_filters_and_pagination(self):
        rows = {
            1: {"id": "tenant-a-1", "content": "alloy typekit emitter deterministic", "account_id": "tenant-a"},
            2: {"id": "tenant-b-1", "content": "alloy typekit emitter deterministic exact", "account_id": "tenant-b"},
            3: {"id": "tenant-a-2", "content": "alloy typekit", "account_id": "tenant-a"},
        }
        coll = _make_collection(rows, allowed_labels=[1, 3])
        res = coll.search_by_keywords(
            "default",
            query="alloy typekit emitter",
            filters={"op": "must", "field": "account_id", "conds": ["tenant-a"]},
            limit=10,
            output_fields=["id", "account_id"],
        )
        ids = [item.id for item in res.data]
        self.assertNotIn("tenant-b-1", ids)
        self.assertEqual(ids, ["tenant-a-1", "tenant-a-2"])
        self.assertEqual(set(res.data[0].fields.keys()), {"id", "account_id"})

        page2 = coll.search_by_keywords(
            "default",
            query="alloy typekit emitter",
            filters={"op": "must", "field": "account_id", "conds": ["tenant-a"]},
            limit=1,
            offset=1,
        )
        self.assertEqual([item.id for item in page2.data], ["tenant-a-2"])

    def test_local_bm25_empty_query_returns_empty_result(self):
        coll = _make_collection({1: {"id": "d1", "content": "hello world"}})
        res = coll.search_by_keywords("default", query="   ", keywords=[])
        self.assertEqual(res.data, [])


if __name__ == "__main__":
    unittest.main()
