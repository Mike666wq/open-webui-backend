"""Exercise external reranking and hybrid result merging without network or models."""

import unittest
from unittest.mock import AsyncMock, call, patch

from langchain_core.documents import Document
from open_webui.retrieval import utils
from open_webui.retrieval.models import external


def hit(index, score):
    return {'index': index, 'relevance_score': score}


def query_result(docs):
    return {
        'distances': [[doc.metadata.get('score') for doc in docs]],
        'documents': [[doc.page_content for doc in docs]],
        'metadatas': [[doc.metadata for doc in docs]],
    }


class RerankFallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.post = self.enterContext(patch.object(external.requests, 'post'))
        self.enterContext(patch.object(utils.Config, 'get', AsyncMock(side_effect=lambda key: key)))
        self.docs = [Document(page_content=text) for text in ('private-a', 'private-b', 'private-c')]
        self.embed = AsyncMock(side_effect=[[1, 0], [[3, 4], [1, 0], [0, 1]]])
        adapter = external.ExternalReranker('secret-key', url='https://invalid.test/secret-url')
        self.rerank = utils.get_reranking_function('external', 'model', adapter)

    async def compress(self, top_n=3, threshold=0, docs=None):
        compressor = utils.RerankCompressor(
            embedding_function=self.embed, reranking_function=self.rerank, top_n=top_n, r_score=threshold
        )
        return await compressor.acompress_documents(self.docs if docs is None else docs, 'private-query')

    async def test_timeout_matches_unconfigured_cosine_and_merges_duplicates(self):
        self.post.side_effect = TimeoutError('secret-key secret-url private-query private-a')
        with self.assertLogs(level='INFO') as logs:
            fallback = query_result(await self.compress(threshold=0.6))
        for secret in ('secret-key', 'secret-url', 'private-query', 'private-a'):
            self.assertNotIn(secret, '\n'.join(logs.output))
        self.assertEqual(
            self.embed.await_args_list,
            [
                call('private-query', 'rag.embedding_query_prefix'),
                call(['private-a', 'private-b', 'private-c'], 'rag.embedding_content_prefix'),
            ],
        )
        self.assertEqual(fallback['distances'], [[1.0, 0.6]])
        self.assertEqual(fallback['documents'], [['private-b', 'private-a']])
        self.rerank = None
        self.embed.side_effect = [[1, 0], [[3, 4], [1, 0], [0, 1]]]
        self.assertEqual(query_result(await self.compress(top_n=2)), fallback)

    async def test_unavailable_http_and_bad_json_fall_back_to_cosine(self):
        failures = [
            ('connection', external.requests.ConnectionError('secret-url unreachable')),
            ('timeout', external.requests.Timeout('secret-key timed out')),
            ('status', external.requests.HTTPError('503 secret-url')),
        ]
        for name, error in failures:
            with self.subTest(name=name), self.assertLogs(external.log, 'ERROR') as logs:
                self.post.side_effect = error
                self.post.return_value.raise_for_status.side_effect = None
                self.embed.side_effect = [[1, 0], [[3, 4], [1, 0], [0, 1]]]
                result = query_result(await self.compress(top_n=3, threshold=0.6))
                self.assertEqual(result['distances'], [[1.0, 0.6]])
                self.assertEqual(result['documents'], [['private-b', 'private-a']])
                self.assertNotIn('secret', '\n'.join(logs.output))

        self.post.side_effect = None
        self.post.return_value.raise_for_status.side_effect = external.requests.HTTPError('503')
        with self.subTest(name='raise_for_status'), self.assertLogs(external.log, 'ERROR'):
            self.embed.side_effect = [[1, 0], [[3, 4], [1, 0], [0, 1]]]
            result = query_result(await self.compress(top_n=3, threshold=0.6))
            self.assertEqual(result['documents'], [['private-b', 'private-a']])

        self.post.return_value.raise_for_status.side_effect = None
        self.post.return_value.json.side_effect = ValueError('not json')
        with self.subTest(name='invalid_json'), self.assertLogs(external.log, 'ERROR'):
            self.embed.side_effect = [[1, 0], [[3, 4], [1, 0], [0, 1]]]
            result = query_result(await self.compress(top_n=3, threshold=0.6))
            self.assertEqual(result['documents'], [['private-b', 'private-a']])

    async def test_malformed_results_fall_back_for_the_whole_batch(self):
        first = hit(0, 0.1)
        second = hit(1, 0.2)
        invalid = [None, [], 'invalid', {}, {'results': None}, {'results': [first, second]}]
        bad_hits = [hit(i, 0.9) for i in (0, -1, 3, True, 2.0, '2')]
        bad_hits += [hit(2, s) for s in (None, True, '0.9', float('nan'), float('inf'), -float('inf'))]
        invalid.extend({'results': [first, second, item]} for item in [*bad_hits, {}, None])
        invalid.append({'results': [hit(0, 0.9), hit(0, 0.8), hit(2, 0.1)]})
        for payload in invalid:
            with self.subTest(payload=payload), self.assertLogs(external.log, 'ERROR'):
                self.post.return_value.json.return_value = payload
                self.post.return_value.json.side_effect = None
                self.post.return_value.raise_for_status.side_effect = None
                self.embed.side_effect = [[1, 0], [[3, 4], [1, 0], [0, 1]]]
                result = query_result(await self.compress(top_n=1))
                self.assertEqual(result['documents'], [['private-b']])
                self.assertEqual(result['distances'], [[1.0]])

    async def test_valid_out_of_order_scores_skip_embedding(self):
        self.post.return_value.json.return_value = {'results': [hit(2, 1), hit(0, 0.2), hit(1, 0.5)]}
        result = query_result(await self.compress(threshold=0.5))
        self.assertEqual(result['documents'], [['private-c', 'private-b']])
        self.assertEqual(result['distances'], [[1.0, 0.5]])
        self.post.assert_called_once()
        self.embed.assert_not_awaited()

    async def test_threshold_excludes_low_scores_and_keeps_boundary(self):
        payload = {'results': [hit(0, 0.4), hit(1, 0.5), hit(2, 0.9)]}
        self.post.return_value.json.return_value = payload
        result = query_result(await self.compress(threshold=0.5))
        self.assertEqual(result['documents'], [['private-c', 'private-b']])
        self.assertEqual(result['distances'], [[0.9, 0.5]])
        self.embed.assert_not_awaited()

        self.post.return_value.json.return_value = payload
        empty = query_result(await self.compress(threshold=0.95))
        self.assertEqual(empty['documents'], [[]])
        self.assertEqual(empty['distances'], [[]])
        self.embed.assert_not_awaited()

    async def test_merge_and_sort_query_results_across_libraries(self):
        first = query_result(
            [
                Document(page_content='alpha', metadata={'score': 0.7}),
                Document(page_content='beta', metadata={'score': 0.2}),
            ]
        )
        second = query_result(
            [
                Document(page_content='beta', metadata={'score': 0.8}),
                Document(page_content='gamma', metadata={'score': 0.5}),
            ]
        )
        merged = utils.merge_and_sort_query_results([first, second], k=3)
        self.assertEqual(merged['documents'], [['beta', 'alpha', 'gamma']])
        self.assertEqual(merged['distances'], [[0.8, 0.7, 0.5]])
        top_two = utils.merge_and_sort_query_results([first, second], k=2)
        self.assertEqual(top_two['documents'], [['beta', 'alpha']])
        self.assertEqual(top_two['distances'], [[0.8, 0.7]])

    async def test_empty_input_or_limit_skips_both_services(self):
        self.assertEqual(self.rerank('private-query', []), [])
        self.assertEqual(await self.compress(docs=[]), [])
        self.assertEqual(await self.compress(top_n=0), [])
        self.post.assert_not_called()
        self.embed.assert_not_awaited()

    async def test_reranker_wrong_length_or_non_finite_scores_fall_back(self):
        self.rerank = lambda query, documents: [0.9] * (len(documents) - 1)
        with self.assertLogs(level='WARNING'):
            result = query_result(await self.compress())
        self.assertEqual(result['documents'], [['private-b', 'private-a', 'private-c']])

        self.embed.side_effect = [[1, 0], [[3, 4], [1, 0], [0, 1]]]
        self.rerank = lambda query, documents: [0.9, float('nan'), 0.1]
        with self.assertLogs(level='WARNING'):
            result = query_result(await self.compress())
        self.assertEqual(result['documents'], [['private-b', 'private-a', 'private-c']])
        self.assertEqual(result['distances'], [[1.0, 0.6, 0.0]])
