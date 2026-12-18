import logging
from math import isfinite
from typing import List, Optional, Tuple

import requests
from open_webui.env import ENABLE_FORWARD_USER_INFO_HEADERS, REQUESTS_VERIFY
from open_webui.retrieval.models.base_reranker import BaseReranker
from open_webui.utils.headers import include_user_info_headers

log = logging.getLogger(__name__)


class ExternalReranker(BaseReranker):
    def __init__(
        self,
        api_key: str,
        url: str = 'http://localhost:8080/v1/rerank',
        model: str = 'reranker',
        timeout: Optional[int] = None,
    ):
        self.api_key = api_key
        self.url = url
        self.model = model
        self.timeout = timeout

    def predict(self, sentences: List[Tuple[str, str]], user=None) -> Optional[List[float]]:
        if not sentences:
            return []
        query = sentences[0][0]
        docs = [i[1] for i in sentences]

        payload = {
            'model': self.model,
            'query': query,
            'documents': docs,
            'top_n': len(docs),
        }

        try:
            headers = {
                'Content-Type': 'application/json',
                'Authorization': f'Bearer {self.api_key}',
            }

            if ENABLE_FORWARD_USER_INFO_HEADERS and user:
                headers = include_user_info_headers(headers, user)

            r = requests.post(
                f'{self.url}',
                headers=headers,
                json=payload,
                timeout=self.timeout,
                verify=REQUESTS_VERIFY,
            )

            r.raise_for_status()
            results = r.json()['results']
            if not isinstance(results, list) or len(results) != len(docs):
                raise ValueError('Incomplete reranking results')

            scores = {}
            for result in results:
                index = result['index']
                score = result['relevance_score']
                if type(index) is not int or not 0 <= index < len(docs) or index in scores:
                    raise ValueError('Invalid reranking index')
                if type(score) not in (int, float) or not isfinite(score):
                    raise ValueError('Invalid reranking score')
                scores[index] = float(score)
            return [scores[i] for i in range(len(docs))]

        except Exception as e:
            log.error('Error in external reranking: %s', type(e).__name__)
            return None
