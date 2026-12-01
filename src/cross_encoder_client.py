#!/usr/bin/env python3
"""
Cross-Encoder（重排序）客戶端模組
==================================

提供本專案可切換的 reranker 實作，解決 graphiti-core 預設行為的命中率問題：

graphiti-core 在未注入 cross_encoder 時，預設使用
`OpenAIRerankerClient(model='gpt-4.1-nano')`，並透過 OPENAI_BASE_URL 打向
本機 Ollama endpoint。Ollama 既無 `gpt-4.1-nano` 模型、也不支援 reranker
所需的 logprobs/logit_bias，導致所有 `*_cross_encoder` recipe（含 advanced_search
與 Web 進階搜尋的預設）在執行 rank() 時直接拋錯，搜尋回傳失敗。

本模組提供：
    - PassthroughCrossEncoder: 安全 no-op，永不拋錯（保底，預設）
    - LLMRerankerClient: 用任意 OpenAI 相容 provider 做相關性評分（不依賴 logprobs）
    - LocalBGEReranker / make_bge_reranker(): 本地 BAAI/bge-reranker-v2-m3（用時載入、閒置卸載）

選擇邏輯集中在 graphiti_mcp_server._create_cross_encoder()，依
CROSS_ENCODER_PROVIDER（llm / bge / none）路由，任何失敗都降級為 Passthrough，
確保搜尋永不因 reranker 崩潰。
"""

import asyncio
import gc
import importlib.util
import json
import logging
import threading
import time
from typing import List, Optional, Tuple

from graphiti_core.cross_encoder.client import CrossEncoderClient

logger = logging.getLogger(__name__)


class PassthroughCrossEncoder(CrossEncoderClient):
    """
    安全的 no-op cross-encoder。

    對所有 passage 回傳固定分數，保持輸入順序（等同不重排）。
    用途：當未設定真實 reranker（CROSS_ENCODER_PROVIDER=none）或 reranker
    初始化失敗時的保底實作，避免 `*_cross_encoder` recipe 因缺少 reranker
    而拋出例外。實際的相關性排序由初篩階段（BM25 + 向量 + RRF）負責。
    """

    async def rank(self, query: str, passages: List[str]) -> List[Tuple[str, float]]:
        return [(passage, 1.0) for passage in passages]


class LLMRerankerClient(CrossEncoderClient):
    """
    以任意 OpenAI 相容 LLM 做相關性重排的 cross-encoder。

    與 graphiti-core 內建的 OpenAIRerankerClient 不同，本實作**不依賴
    logprobs / logit_bias**（Ollama 不支援、DeepSeek/GLM/OpenRouter 支援度不一），
    改用單次批次 prompt 讓 LLM 對每個 passage 輸出 0.0~1.0 相關性分數（JSON），
    因此對所有 OpenAI 相容端點通用。

    成本控制：只對前 top_n 個候選送 LLM 評分，其餘候選保留初篩順序排在後面，
    既不丟失候選、又限制每次搜尋的 LLM 呼叫成本（單次呼叫）。
    任何評分失敗都退回初篩順序（不拋錯，不影響搜尋可用性）。
    """

    def __init__(
        self,
        model: str,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        top_n: int = 10,
    ):
        # 延遲 import，避免無謂依賴載入
        from openai import AsyncOpenAI

        self.model = model
        self.top_n = max(1, top_n)
        self._client = AsyncOpenAI(api_key=api_key or "not-needed", base_url=base_url or None)

    async def rank(self, query: str, passages: List[str]) -> List[Tuple[str, float]]:
        if not passages:
            return []

        head = list(passages[: self.top_n])
        tail = list(passages[self.top_n :])

        try:
            scores = await self._score(query, head)
        except Exception as e:
            logger.warning(f"LLM reranker 評分失敗，保留初篩順序：{e}")
            scores = [0.5] * len(head)

        ranked: List[Tuple[str, float]] = sorted(
            zip(head, scores), key=lambda x: x[1], reverse=True
        )
        # 超出 top_n 的候選不送評分，給 0 分排在重排結果之後（保持原相對順序）
        ranked.extend((p, 0.0) for p in tail)
        return ranked

    async def _score(self, query: str, passages: List[str]) -> List[float]:
        numbered = "\n".join(f"[{i}] {p}" for i, p in enumerate(passages))
        system = (
            "You are a relevance scoring engine for a knowledge-graph search system. "
            "Score how relevant each passage is to the query."
        )
        user = (
            "Given the QUERY and the numbered PASSAGES, score each passage's relevance "
            "to the query from 0.0 (irrelevant) to 1.0 (highly relevant).\n"
            'Respond ONLY with a JSON object of the form '
            '{"scores": [{"index": <int>, "score": <float>}, ...]} '
            "covering every passage index.\n\n"
            f"QUERY: {query}\n\nPASSAGES:\n{numbered}"
        )

        resp = await self._client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0,
            response_format={"type": "json_object"},
        )
        content = (resp.choices[0].message.content or "{}").strip()
        data = json.loads(content)

        score_map = {}
        for item in data.get("scores", []):
            try:
                score_map[int(item["index"])] = float(item["score"])
            except (KeyError, TypeError, ValueError):
                continue

        # 缺漏的 index 給中性分 0.5；clamp 至 [0, 1]
        return [max(0.0, min(1.0, score_map.get(i, 0.5))) for i in range(len(passages))]


class LocalBGEReranker(CrossEncoderClient):
    """
    本地 BAAI/bge-reranker-v2-m3 重排器，以「不長期佔用記憶體」為前提設計。

    服務長期不重啟，與使用者的開發工作共用整台機器的記憶體，因此：
        - 首次 rank() 才載入模型；閒置 idle_unload_sec 秒後整個卸載（0 = 常駐）。
        - 每次推論後釋放 GPU（MPS/CUDA）運算暫存；不釋放的話暫存會隨輸入長度
          變化累積到數 GB 且不會還給系統。
        - 以鎖序列化推論，避免多個搜尋同時進來時各自配置暫存而疊加。
        - max_length 限制單筆 token 數；fp16 僅在 GPU 上啟用（CPU 半精度很慢）。
    任何載入或推論失敗都回傳原順序（固定分數），不讓搜尋因重排器崩潰。
    """

    MODEL_NAME = "BAAI/bge-reranker-v2-m3"
    # 載入失敗後的重試冷卻：不冷卻的話每次搜尋都會在鎖內重載、失敗，拖慢所有搜尋。
    LOAD_RETRY_BACKOFF_SEC = 300

    def __init__(self, max_length: int = 512, fp16: bool = True, idle_unload_sec: int = 600):
        self.max_length = max_length
        self.fp16 = fp16
        self.idle_unload_sec = idle_unload_sec
        self._model = None
        self._device: Optional[str] = None
        self._lock = threading.Lock()
        self._last_used = 0.0
        self._timer: Optional[threading.Timer] = None
        self._load_failed_at: Optional[float] = None

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def available(self) -> bool:
        """False 代表最近載入失敗、仍在冷卻期，此時重排不會生效。"""
        failed = self._load_failed_at
        return failed is None or time.time() - failed >= self.LOAD_RETRY_BACKOFF_SEC

    def _load_locked(self) -> None:
        import torch
        from sentence_transformers import CrossEncoder

        if torch.backends.mps.is_available():
            device = "mps"
        elif torch.cuda.is_available():
            device = "cuda"
        else:
            device = "cpu"
        model_kwargs = {}
        if self.fp16 and device != "cpu":
            model_kwargs["torch_dtype"] = torch.float16
        started = time.time()
        self._model = CrossEncoder(
            self.MODEL_NAME,
            device=device,
            max_length=self.max_length,
            model_kwargs=model_kwargs,
        )
        self._device = device
        logger.info(
            f"BGE reranker 已載入（device={device}, fp16={bool(model_kwargs)}, "
            f"max_length={self.max_length}, {time.time() - started:.1f}s）"
        )

    def _release_cache(self) -> None:
        try:
            import torch

            if self._device == "mps":
                torch.mps.empty_cache()
            elif self._device == "cuda":
                torch.cuda.empty_cache()
        except Exception as e:  # 釋放失敗不影響結果，但要留下紀錄以便追查記憶體
            logger.warning(f"BGE reranker 釋放運算暫存失敗: {e}")

    def _unload_locked(self) -> None:
        if self._model is None:
            return
        self._model = None
        gc.collect()
        self._release_cache()
        logger.info("BGE reranker 閒置逾時，已卸載並釋放記憶體")

    def unload(self) -> None:
        """立即卸載模型（關閉服務或手動釋放時用）。"""
        with self._lock:
            self._unload_locked()

    def _maybe_unload(self) -> None:
        with self._lock:
            if self._model is not None and time.time() - self._last_used >= self.idle_unload_sec:
                self._unload_locked()

    def _schedule_unload(self) -> None:
        if self.idle_unload_sec <= 0:
            return
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(self.idle_unload_sec, self._maybe_unload)
        self._timer.daemon = True
        self._timer.start()

    def _predict(self, pairs: List[List[str]]) -> List[float]:
        with self._lock:
            if self._model is None:
                if not self.available:
                    raise RuntimeError("BGE 模型最近載入失敗，冷卻期內不重試")
                try:
                    self._load_locked()
                except Exception:
                    self._load_failed_at = time.time()
                    raise
                self._load_failed_at = None
            try:
                scores = self._model.predict(pairs)
            finally:
                self._release_cache()
                self._last_used = time.time()
        return [float(x) for x in scores]

    async def rank(self, query: str, passages: List[str]) -> List[Tuple[str, float]]:
        if not passages:
            return []
        pairs = [[query, passage] for passage in passages]
        loop = asyncio.get_running_loop()
        try:
            scores = await loop.run_in_executor(None, self._predict, pairs)
        except Exception as e:
            logger.error(f"BGE reranker 推論失敗，本次維持原順序: {e}")
            return [(passage, 1.0) for passage in passages]
        finally:
            self._schedule_unload()
        return sorted(zip(passages, scores), key=lambda x: x[1], reverse=True)


def make_bge_reranker(
    max_length: int = 512, fp16: bool = True, idle_unload_sec: int = 600
) -> Optional[CrossEncoderClient]:
    """
    建立本地 BGE reranker。只檢查相依套件是否存在，不在此載入模型（首次 rank 才載入）。
    缺少 sentence-transformers 時回傳 None，由呼叫端降級為 Passthrough。
    """
    if importlib.util.find_spec("sentence_transformers") is None:
        logger.warning(
            "BGE reranker 不可用（需安裝 sentence-transformers：uv sync --extra reranker）"
        )
        return None
    return LocalBGEReranker(
        max_length=max_length, fp16=fp16, idle_unload_sec=idle_unload_sec
    )
