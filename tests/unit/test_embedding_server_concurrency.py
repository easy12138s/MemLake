"""Embedding 服务并发安全回归测试。

用非线程安全的 model/tokenizer 故障注入替身，并发调用真实 /embed、/rerank
端点处理函数，复现 transformers tokenizer 的 "Already borrowed"：一个请求
仍在 tokenizer（截断准备 + encode/predict 分词）危险区时，另一个请求进入
同一 tokenizer 即抛错。普通单测不加载真实模型。
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import sys
import threading
import time
import types
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest
import structlog

_DEPLOY_DIR = Path(__file__).resolve().parents[2] / "deploy"
_ALREADY_BORROWED = "Already borrowed"


class FaultInjectingTokenizer:
    """模拟 tokenizer._encode_plus 的非线程安全借用状态。

    - 同一 tokenizer 的 _encode_plus 同时只允许一个线程持有；
    - 持有者首次进入时等待竞争者，使“无锁并发”确定性失败；
    - truncate 与 encode/predict 的分词都经过 _encode_plus，
      锁安装在 _encode_plus 上即可覆盖两段。
    """

    _WAIT_TIMEOUT = 0.25
    _HOLD_SECONDS = 0.02

    def __init__(self, label: str) -> None:
        self.label = label
        self._state = threading.Lock()
        self._owner: int | None = None
        self._contender = threading.Event()
        self._wait_on_first_entry = True
        self.overlap_count = 0
        self.overlap_phases: list[tuple[str, str]] = []
        self.phase_log: list[tuple[int, str]] = []

    def reset(self) -> None:
        with self._state:
            self._owner = None
            self._contender.clear()
            self._wait_on_first_entry = True
            self.overlap_count = 0
            self.overlap_phases = []
            self.phase_log = []

    def _encode_plus(self, text: str, *, phase: str = "tokenize", **kwargs):
        del kwargs
        tid = threading.get_ident()
        wait_first = False
        with self._state:
            if self._owner is not None and self._owner != tid:
                self.overlap_count += 1
                self.overlap_phases.append((phase, "borrow"))
                self._contender.set()
                raise RuntimeError(_ALREADY_BORROWED)
            self._owner = tid
            if self._wait_on_first_entry:
                self._wait_on_first_entry = False
                wait_first = True
            self.phase_log.append((tid, f"{phase}:start"))
        if wait_first:
            # 无锁时给并发请求进入窗口；有锁时超时后继续，不构成死锁。
            self._contender.wait(self._WAIT_TIMEOUT)
        time.sleep(self._HOLD_SECONDS)
        try:
            return list(text)
        finally:
            with self._state:
                self.phase_log.append((tid, f"{phase}:end"))
                self._owner = None
                self._contender.clear()

    def encode(
        self,
        text: str,
        *,
        max_length: int | None = None,
        truncation: bool = False,
        add_special_tokens: bool = False,
    ):
        del max_length, truncation, add_special_tokens
        return self._encode_plus(text, phase="truncate")

    def decode(self, token_ids, *, skip_special_tokens: bool = False):
        del skip_special_tokens
        return "".join(token_ids)

    def num_special_tokens_to_add(self, *, pair: bool) -> int:
        assert pair is True
        return 2


class FaultInjectingEmbeddingModel:
    """SentenceTransformer 替身：encode 内部再次借用同一 tokenizer。"""

    def __init__(self, model_path: str, device: str) -> None:
        del model_path, device
        self.max_seq_length = 2048
        self.tokenizer = FaultInjectingTokenizer("embed")

    def get_embedding_dimension(self) -> int:
        return 1024

    def encode(self, texts, **kwargs):
        del kwargs
        start = np.arange(1024, dtype=np.float32)
        vectors = []
        for index, text in enumerate(texts):
            self.tokenizer._encode_plus(text, phase="encode")
            vectors.append(start + float(len(text) + index))
        return np.asarray(vectors, dtype=np.float32)


class FaultInjectingReranker:
    """CrossEncoder 替身：predict 内部借用 reranker tokenizer。"""

    def __init__(self, model_path: str, device: str) -> None:
        del model_path, device
        self.max_length = 512
        self.tokenizer = FaultInjectingTokenizer("rerank")

    def predict(self, pairs):
        scores = []
        for query, document in pairs:
            self.tokenizer._encode_plus(query + document, phase="predict")
            scores.append(float(len(query) + len(document)))
        return np.asarray(scores, dtype=np.float32)


class _FakeHTTPExceptionError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class _FakeFastAPI:
    """只保留测试所需的装饰器注册行为；单测直接调用真实端点函数。"""

    def __init__(self, *args, **kwargs) -> None:
        del args, kwargs

    def get(self, path: str):
        del path
        return lambda function: function

    def post(self, path: str, response_model=None):
        del path, response_model
        return lambda function: function


class _FakePlainTextResponse:
    def __init__(self, content: str, media_type: str | None = None) -> None:
        self.content = content
        self.media_type = media_type


@pytest.fixture(scope="module")
def embedding_server() -> Iterator[types.ModuleType]:
    """以替身加载 deploy/embedding_server.py，绝不加载真实模型。"""
    fake_st = types.ModuleType("sentence_transformers")
    fake_st.SentenceTransformer = FaultInjectingEmbeddingModel
    fake_st.CrossEncoder = FaultInjectingReranker
    fake_fastapi = types.ModuleType("fastapi")
    fake_fastapi.FastAPI = _FakeFastAPI
    fake_fastapi.HTTPException = _FakeHTTPExceptionError
    fake_fastapi_responses = types.ModuleType("fastapi.responses")
    fake_fastapi_responses.PlainTextResponse = _FakePlainTextResponse

    saved_root_handlers = list(logging.getLogger().handlers)
    saved_root_level = logging.getLogger().level
    saved_structlog = structlog.get_config()
    old_modules = {
        name: sys.modules.get(name)
        for name in ("sentence_transformers", "fastapi", "fastapi.responses")
    }
    old_env = {
        key: os.environ.get(key)
        for key in ("EMBEDDING_PROVIDER", "MODEL_PATH", "RERANK_MODEL_PATH")
    }

    sys.modules["sentence_transformers"] = fake_st
    sys.modules["fastapi"] = fake_fastapi
    sys.modules["fastapi.responses"] = fake_fastapi_responses
    sys.path.insert(0, str(_DEPLOY_DIR))
    os.environ["EMBEDDING_PROVIDER"] = "local"
    os.environ["MODEL_PATH"] = "/fake/embedding-model"
    os.environ["RERANK_MODEL_PATH"] = "/fake/reranker-model"
    try:
        spec = importlib.util.spec_from_file_location(
            "embedding_server_under_concurrency_test",
            _DEPLOY_DIR / "embedding_server.py",
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(_DEPLOY_DIR))
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        for name, previous in old_modules.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
        root = logging.getLogger()
        root.handlers[:] = saved_root_handlers
        root.setLevel(saved_root_level)
        structlog.configure(**saved_structlog)

    yield module


async def _call_many(endpoint, requests: list) -> list:
    """并发调用端点函数；保持异常原样返回，避免测试在断言前中断。"""
    return await asyncio.gather(
        *(asyncio.to_thread(endpoint, request) for request in requests),
        return_exceptions=True,
    )


def _assert_all_succeeded(results: list) -> None:
    failures = [result for result in results if isinstance(result, BaseException)]
    assert not failures, failures


async def test_concurrent_embed_requests_do_not_share_tokenizer(embedding_server):
    tokenizer = embedding_server.model.tokenizer
    tokenizer.reset()

    responses = await _call_many(
        embedding_server.embed,
        [
            embedding_server.EmbedRequest(texts=[f"合成文本-{i}"])
            for i in range(4)
        ],
    )

    _assert_all_succeeded(responses)
    assert tokenizer.overlap_count == 0, tokenizer.overlap_phases
    for response in responses:
        assert response.dimension == 1024
        assert len(response.embeddings) == 1
        assert len(response.embeddings[0]) == 1024


async def test_concurrent_rerank_requests_do_not_share_tokenizer(embedding_server):
    tokenizer = embedding_server._reranker.tokenizer
    tokenizer.reset()

    responses = await _call_many(
        embedding_server.rerank,
        [
            embedding_server.RerankRequest(
                query=f"合成查询-{i}",
                texts=[f"文档-{i}-0", f"文档-{i}-1", f"文档-{i}-2"],
            )
            for i in range(4)
        ],
    )

    _assert_all_succeeded(responses)
    assert tokenizer.overlap_count == 0, tokenizer.overlap_phases
    for response in responses:
        assert len(response.scores) == 3
        assert sorted(response.order) == [0, 1, 2]


async def test_mixed_embed_and_rerank_requests_keep_models_isolated(embedding_server):
    embed_tokenizer = embedding_server.model.tokenizer
    rerank_tokenizer = embedding_server._reranker.tokenizer
    embed_tokenizer.reset()
    rerank_tokenizer.reset()

    embed_requests = [
        embedding_server.EmbedRequest(texts=[f"混合文本-{i}"])
        for i in range(3)
    ]
    rerank_requests = [
        embedding_server.RerankRequest(
            query=f"混合查询-{i}",
            texts=[f"混合文档-{i}-0", f"混合文档-{i}-1"],
        )
        for i in range(3)
    ]
    embed_tasks = [
        asyncio.to_thread(embedding_server.embed, request)
        for request in embed_requests
    ]
    rerank_tasks = [
        asyncio.to_thread(embedding_server.rerank, request)
        for request in rerank_requests
    ]
    responses = await asyncio.gather(*embed_tasks, *rerank_tasks, return_exceptions=True)

    _assert_all_succeeded(responses)
    assert embed_tokenizer.overlap_count == 0, embed_tokenizer.overlap_phases
    assert rerank_tokenizer.overlap_count == 0, rerank_tokenizer.overlap_phases


async def test_truncation_and_inference_tokenizer_calls_are_serialized(
    embedding_server,
):
    """截断准备与 encode 的分词核心都必须进入同一 tokenizer 保护。"""
    tokenizer = embedding_server.model.tokenizer
    tokenizer.reset()

    responses = await _call_many(
        embedding_server.embed,
        [
            embedding_server.EmbedRequest(texts=[f"危险区-{i}" * 8])
            for i in range(4)
        ],
    )

    _assert_all_succeeded(responses)
    assert tokenizer.overlap_count == 0, tokenizer.overlap_phases
    phases = {phase.split(":")[0] for _, phase in tokenizer.phase_log}
    assert {"truncate", "encode"} <= phases, tokenizer.phase_log
