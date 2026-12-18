"""Isolated tests for hybrid retrieval fast paths and explicit hybrid opt-out."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if not os.environ.get('DATA_DIR'):
    _RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-hybrid-search-')
    os.environ['DATA_DIR'] = _RUNTIME_DIR
    os.environ.setdefault('DATABASE_URL', f'sqlite:///{Path(_RUNTIME_DIR) / "webui.db"}')
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'hybrid-search-test-secret'
os.environ.pop('SERVICE_DISPATCH_MCP_URL', None)
os.environ.pop('SERVICE_DISPATCH_MCP_TOKEN', None)
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

from fastapi import HTTPException  # noqa: E402
from open_webui.retrieval import utils as retrieval_utils  # noqa: E402
from open_webui.retrieval.vector.main import GetResult, SearchResult  # noqa: E402
from open_webui.routers import retrieval as retrieval_router  # noqa: E402


class FakeVectorDB:
    def __init__(self, *, search_result=None, collection_result=None, get_error=None):
        self.search_result_value = search_result
        self.collection_result_value = collection_result
        self.get_error = get_error
        self.search_calls = []
        self.get_calls = []
        self.supports_hybrid_search = False

    async def search(self, collection_name, vectors, filter=None, limit=10):
        self.search_calls.append((collection_name, vectors, filter, limit))
        return self.search_result_value

    async def get(self, collection_name):
        self.get_calls.append(collection_name)
        if self.get_error:
            raise self.get_error
        return self.collection_result_value


class RecordingEmbedding:
    def __init__(self, vector_for=None):
        self.calls = []
        self.vector_for = vector_for or {}

    def _vector(self, text):
        return list(self.vector_for.get(text, [1.0, 0.0]))

    async def __call__(self, text, prefix=None):
        if isinstance(text, list):
            self.calls.append((list(text), prefix))
            return [self._vector(item) for item in text]
        self.calls.append((text, prefix))
        return self._vector(text)


def search_result(documents, distances, metadata=None):
    documents = [list(documents)]
    metadata = metadata or {}
    metas = [[dict(metadata.get(idx, {}), source=f'f{idx + 1}') for idx in range(len(documents[0]))]]
    ids = [[f'id{idx + 1}' for idx in range(len(documents[0]))]]
    return SearchResult(
        ids=ids,
        documents=documents,
        metadatas=metas,
        distances=[list(distances)],
    )


def collection_result(documents, metadata=None):
    metadata = metadata or {}
    metas = [[dict(metadata.get(idx, {}), source=f'f{idx + 1}') for idx in range(len(documents))]]
    ids = [[f'col{idx + 1}' for idx in range(len(documents))]]
    return GetResult(ids=ids, documents=[list(documents)], metadatas=metas)


class HybridSearchPathTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config_get_patch = patch.object(
            retrieval_utils.Config,
            'get',
            new=AsyncMock(return_value=None),
        )
        self.config_get_patch.start()
        self.addCleanup(self.config_get_patch.stop)

    async def test_zero_bm25_weight_skips_collection_fetch_and_preserves_dedupe_order(self):
        fake_db = FakeVectorDB(
            search_result=search_result(
                ['alpha timer', 'alpha timer', 'beta pwm', 'gamma gpio'],
                [0.9, 0.8, 0.5, 0.2],
            ),
            get_error=AssertionError('full collection fetch must not run at zero BM25 weight'),
        )
        embedding = RecordingEmbedding()
        rerank_calls = []
        score_map = {'alpha timer': 0.2, 'beta pwm': 0.8, 'gamma gpio': 0.6}

        def rerank(query, documents):
            texts = [doc.page_content for doc in documents]
            rerank_calls.append(texts)
            return [score_map[text] for text in texts]

        with patch.object(retrieval_utils, 'ASYNC_VECTOR_DB_CLIENT', fake_db):
            result = await retrieval_utils.query_collection_with_hybrid_search(
                collection_names=['kb1'],
                queries=['timer pwm'],
                embedding_function=embedding,
                k=10,
                reranking_function=rerank,
                k_reranker=20,
                r=0.0,
                hybrid_bm25_weight=0.0,
                enable_enriched_texts=False,
            )

        self.assertEqual(fake_db.get_calls, [])
        self.assertEqual(len(fake_db.search_calls), 1)
        self.assertEqual(rerank_calls, [['alpha timer', 'beta pwm', 'gamma gpio']])
        self.assertEqual(len(embedding.calls), 1)
        self.assertEqual(result['documents'], [['beta pwm', 'gamma gpio', 'alpha timer']])
        self.assertEqual(result['distances'], [[0.8, 0.6, 0.2]])
        metas = result['metadatas'][0]
        self.assertEqual([meta['score'] for meta in metas], [0.8, 0.6, 0.2])
        self.assertEqual(len({meta['_chunk_hash'] for meta in metas}), 3)
        self.assertEqual([meta['source'] for meta in metas], ['f3', 'f4', 'f1'])

    async def test_direct_query_doc_with_zero_weight_skips_collection_fetch(self):
        fake_db = FakeVectorDB(
            search_result=search_result(['dot one', 'dot two'], [0.7, 0.3]),
            get_error=AssertionError('full collection fetch must not run at zero BM25 weight'),
        )
        embedding = RecordingEmbedding()

        def rerank(query, documents):
            return [0.4 for _ in documents]

        with patch.object(retrieval_utils, 'ASYNC_VECTOR_DB_CLIENT', fake_db):
            result = await retrieval_utils.query_doc_with_hybrid_search(
                collection_name='kb1',
                collection_result=None,
                query='dot',
                embedding_function=embedding,
                k=2,
                reranking_function=rerank,
                k_reranker=2,
                r=0.0,
                hybrid_bm25_weight=0.0,
            )

        self.assertEqual(fake_db.get_calls, [])
        self.assertEqual(len(fake_db.search_calls), 1)
        self.assertEqual(result['documents'], [['dot one', 'dot two']])
        self.assertEqual(result['distances'], [[0.4, 0.4]])

    async def test_positive_bm25_weight_still_fetches_collection_and_fuses(self):
        docs = ['shared doc', 'bm25 only doc', 'third doc']
        fake_db = FakeVectorDB(
            collection_result=collection_result(docs),
            search_result=search_result(['shared doc', 'vector only doc'], [0.95, 0.85]),
        )
        embedding = RecordingEmbedding()

        def rerank(query, documents):
            return [0.5 for _ in documents]

        with patch.object(retrieval_utils, 'ASYNC_VECTOR_DB_CLIENT', fake_db):
            result = await retrieval_utils.query_collection_with_hybrid_search(
                collection_names=['kb1'],
                queries=['shared'],
                embedding_function=embedding,
                k=10,
                reranking_function=rerank,
                k_reranker=20,
                r=0.0,
                hybrid_bm25_weight=0.5,
                enable_enriched_texts=False,
            )

        self.assertEqual(fake_db.get_calls, ['kb1'])
        self.assertEqual(len(fake_db.search_calls), 1)
        self.assertEqual(len(embedding.calls), 1)
        self.assertTrue(result['documents'][0])
        self.assertIn('vector only doc', result['documents'][0])

    async def test_rerank_failure_falls_back_to_cosine_without_collection_fetch(self):
        fake_db = FakeVectorDB(
            search_result=search_result(['alpha', 'beta', 'gamma'], [0.9, 0.8, 0.7]),
            get_error=AssertionError('full collection fetch must not run at zero BM25 weight'),
        )
        embedding = RecordingEmbedding(
            {
                'timer': [1.0, 0.0],
                'alpha': [1.0, 0.0],
                'beta': [0.0, 1.0],
                'gamma': [0.6, 0.8],
            }
        )
        rerank_calls = []

        def failing_rerank(query, documents):
            rerank_calls.append(len(documents))
            return None

        with patch.object(retrieval_utils, 'ASYNC_VECTOR_DB_CLIENT', fake_db):
            result = await retrieval_utils.query_collection_with_hybrid_search(
                collection_names=['kb1'],
                queries=['timer'],
                embedding_function=embedding,
                k=10,
                reranking_function=failing_rerank,
                k_reranker=20,
                r=0.0,
                hybrid_bm25_weight=0.0,
                enable_enriched_texts=False,
            )

        self.assertEqual(fake_db.get_calls, [])
        self.assertEqual(rerank_calls, [3])
        self.assertEqual(result['documents'], [['alpha', 'gamma', 'beta']])
        self.assertEqual(result['distances'], [[1.0, 0.6, 0.0]])
        # vector search query + cosine fallback query + cosine fallback documents
        self.assertEqual(len(embedding.calls), 3)

    async def test_query_collection_honors_explicit_hybrid_false_and_keeps_default(self):
        config = {
            'rag.enable_hybrid_search': True,
            'rag.embedding_query_prefix': None,
            'rag.top_k_reranker': 20,
            'rag.relevance_threshold': 0.0,
            'rag.hybrid_bm25_weight': 0.0,
            'rag.enable_hybrid_search_enriched_texts': False,
        }

        class DummyResult:
            def model_dump(self):
                return {
                    'documents': [['raw vector doc']],
                    'metadatas': [[{'file_id': 'f1'}]],
                    'distances': [[0.9]],
                }

        def fake_query_doc(collection_name, k, query_embedding, user=None):
            return DummyResult()

        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(RERANKING_FUNCTION=AsyncMock())))

        async def embedding_function(queries, prefix=None):
            return [[0.1, 0.2] for _ in queries]

        with (
            patch.object(retrieval_utils.Config, 'get_many', new=AsyncMock(return_value=config)),
            patch.object(retrieval_utils, 'query_doc', side_effect=fake_query_doc),
            patch.object(
                retrieval_utils,
                'query_collection_with_hybrid_search',
                new=AsyncMock(side_effect=AssertionError('hybrid must be skipped')),
            ) as hybrid_mock,
        ):
            raw = await retrieval_utils.query_collection(
                request,
                collection_names=['kb1'],
                queries=['timer'],
                embedding_function=embedding_function,
                k=3,
                hybrid_search=False,
            )

        self.assertEqual(raw['documents'], [['raw vector doc']])
        self.assertEqual(hybrid_mock.await_count, 0)

        hybrid_result = {
            'documents': [['hybrid doc']],
            'metadatas': [[{'file_id': 'f1'}]],
            'distances': [[0.8]],
        }
        with (
            patch.object(retrieval_utils.Config, 'get_many', new=AsyncMock(return_value=config)),
            patch.object(
                retrieval_utils,
                'query_collection_with_hybrid_search',
                new=AsyncMock(return_value=hybrid_result),
            ) as hybrid_mock,
        ):
            default = await retrieval_utils.query_collection(
                request,
                collection_names=['kb1'],
                queries=['timer'],
                embedding_function=embedding_function,
                k=3,
            )

        self.assertEqual(default, hybrid_result)
        self.assertEqual(hybrid_mock.await_count, 1)


class HybridRouterTests(unittest.IsolatedAsyncioTestCase):
    def _request(self):
        return SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    EMBEDDING_FUNCTION=AsyncMock(return_value=[0.1, 0.2]),
                    RERANKING_FUNCTION=None,
                )
            )
        )

    def _config(self):
        return {
            'rag.enable_hybrid_search': True,
            'rag.top_k': 10,
            'rag.top_k_reranker': 20,
            'rag.relevance_threshold': 0.0,
            'rag.hybrid_bm25_weight': 0.0,
            'rag.enable_hybrid_search_enriched_texts': False,
            'rag.embedding_query_prefix': '',
        }

    async def test_handler_explicit_hybrid_false_calls_query_collection_without_hybrid_reentry(self):
        user = SimpleNamespace(id='u1', role='user')
        form = retrieval_router.QueryCollectionsForm(collection_names=['kb1'], query='timer pwm', hybrid=False)
        raw_result = {'documents': [['raw']], 'metadatas': [[{}]], 'distances': [[0.9]]}
        access = AsyncMock()
        raw_query = AsyncMock(return_value=raw_result)
        hybrid_query = AsyncMock(side_effect=AssertionError('hybrid must not be called'))

        with (
            patch.object(retrieval_router.Config, 'get_many', new=AsyncMock(return_value=self._config())),
            patch.object(retrieval_router, '_validate_collection_access', access),
            patch.object(retrieval_router, 'query_collection', raw_query),
            patch.object(retrieval_router, 'query_collection_with_hybrid_search', hybrid_query),
        ):
            result = await retrieval_router.query_collection_handler(self._request(), form, user=user)

        self.assertEqual(result, raw_result)
        access.assert_awaited_once_with(['kb1'], user)
        hybrid_query.assert_not_called()
        raw_query.assert_awaited_once()
        self.assertIs(raw_query.await_args.kwargs['hybrid_search'], False)
        self.assertEqual(raw_query.await_args.kwargs['user'], user)

    async def test_handler_hybrid_true_and_default_still_use_hybrid_path(self):
        user = SimpleNamespace(id='u1', role='user')
        hybrid_result = {'documents': [['hybrid']], 'metadatas': [[{}]], 'distances': [[0.8]]}
        access = AsyncMock()
        raw_query = AsyncMock(side_effect=AssertionError('raw path must not be called'))
        hybrid_query = AsyncMock(return_value=hybrid_result)

        for hybrid in (True, None):
            access.reset_mock()
            hybrid_query.reset_mock()
            form = retrieval_router.QueryCollectionsForm(collection_names=['kb1'], query='timer pwm', hybrid=hybrid)
            with (
                patch.object(retrieval_router.Config, 'get_many', new=AsyncMock(return_value=self._config())),
                patch.object(retrieval_router, '_validate_collection_access', access),
                patch.object(retrieval_router, 'query_collection', raw_query),
                patch.object(retrieval_router, 'query_collection_with_hybrid_search', hybrid_query),
            ):
                result = await retrieval_router.query_collection_handler(self._request(), form, user=user)
            self.assertEqual(result, hybrid_result)
            access.assert_awaited_once_with(['kb1'], user)
            hybrid_query.assert_awaited_once()
            raw_query.assert_not_called()

    async def test_handler_denies_inaccessible_collection_before_dispatch(self):
        user = SimpleNamespace(id='u1', role='user')
        form = retrieval_router.QueryCollectionsForm(collection_names=['secret-kb'], query='timer pwm', hybrid=False)
        access = AsyncMock(side_effect=HTTPException(status_code=403, detail='denied'))
        raw_query = AsyncMock(side_effect=AssertionError('must not query denied collection'))
        hybrid_query = AsyncMock(side_effect=AssertionError('must not query denied collection'))

        with (
            patch.object(retrieval_router.Config, 'get_many', new=AsyncMock(return_value=self._config())),
            patch.object(retrieval_router, '_validate_collection_access', access),
            patch.object(retrieval_router, 'query_collection', raw_query),
            patch.object(retrieval_router, 'query_collection_with_hybrid_search', hybrid_query),
        ):
            with self.assertRaises(HTTPException) as caught:
                await retrieval_router.query_collection_handler(self._request(), form, user=user)

        self.assertEqual(caught.exception.status_code, 403)
        access.assert_awaited_once_with(['secret-kb'], user)
        raw_query.assert_not_called()
        hybrid_query.assert_not_called()


if __name__ == '__main__':
    unittest.main()
