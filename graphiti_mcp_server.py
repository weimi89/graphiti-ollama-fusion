#!/usr/bin/env python3
"""
Graphiti Ollama MCP Server
==========================

基於知識圖譜的 AI 代理記憶服務，使用 Ollama 作為本地 LLM 後端。

主要功能：
    - 記憶添加與檢索（支援安全模式和完整模式）
    - 節點與事實搜索
    - 記憶片段管理
    - 多種傳輸模式支援（stdio, SSE, HTTP streamable）

技術特點：
    - 解決 IndexError 問題，提升穩定性
    - 支援 Pydantic 驗證修復
    - 完整的錯誤處理機制
    - 並發安全的初始化機制

作者：RD-CAT
版本：1.0.0
"""

import argparse
import asyncio
import logging
import os
import re
import sys
import time
import uuid as uuid_mod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

# 載入本地模組
from src.config import GraphitiConfig, load_config
from src.i18n import t
from src.exceptions import (
    GraphitiMCPError,
    handle_exception,
    create_error_response,
    CommonErrors,
)
from src.logging_setup import (
    setup_logging,
    log_system_info,
    log_config_summary,
    log_operation_start,
    log_operation_success,
    log_operation_error,
)
from src.ollama_graphiti_client import OptimizedOllamaClient
from src.ollama_embedder import OllamaEmbedder
from src.cross_encoder_client import (
    PassthroughCrossEncoder,
    LLMRerankerClient,
    make_bge_reranker,
)
from src.timezone_utils import configure_timezone, format_timestamp
from src.task_store import get_task_store, initialize_task_store

# Groq 客戶端（按需載入）
try:
    from graphiti_core.llm_client.groq_client import GroqClient
    GROQ_AVAILABLE = True
except ImportError:
    GROQ_AVAILABLE = False

# GLM（智谱 AI）客戶端
try:
    from src.glm_client import GlmClient
    from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig
    GLM_AVAILABLE = True
except ImportError:
    GLM_AVAILABLE = False

# OpenRouter 客戶端
try:
    from src.openrouter_client import OpenRouterClient
    OPENROUTER_AVAILABLE = True
except ImportError:
    OPENROUTER_AVAILABLE = False

# DeepSeek 客戶端
try:
    from src.deepseek_client import DeepSeekClient
    DEEPSEEK_AVAILABLE = True
except ImportError:
    DEEPSEEK_AVAILABLE = False

# 載入 Graphiti 核心模組
from graphiti_core import Graphiti
from graphiti_core.llm_client.config import LLMConfig
from graphiti_core.edges import EntityEdge
from graphiti_core.nodes import EntityNode, EpisodicNode, EpisodeType, CommunityNode
from pydantic import BaseModel
from graphiti_core.search.search_config import SearchConfig, SearchResults
from graphiti_core.search.search_config_recipes import (
    NODE_HYBRID_SEARCH_RRF,
    COMBINED_HYBRID_SEARCH_RRF,
    COMBINED_HYBRID_SEARCH_MMR,
    COMBINED_HYBRID_SEARCH_CROSS_ENCODER,
    EDGE_HYBRID_SEARCH_RRF,
    EDGE_HYBRID_SEARCH_MMR,
    EDGE_HYBRID_SEARCH_NODE_DISTANCE,
    EDGE_HYBRID_SEARCH_EPISODE_MENTIONS,
    EDGE_HYBRID_SEARCH_CROSS_ENCODER,
    NODE_HYBRID_SEARCH_MMR,
    NODE_HYBRID_SEARCH_NODE_DISTANCE,
    NODE_HYBRID_SEARCH_EPISODE_MENTIONS,
    NODE_HYBRID_SEARCH_CROSS_ENCODER,
    COMMUNITY_HYBRID_SEARCH_RRF,
    COMMUNITY_HYBRID_SEARCH_MMR,
    COMMUNITY_HYBRID_SEARCH_CROSS_ENCODER,
)
from graphiti_core.search.search_filters import (
    SearchFilters,
    DateFilter,
    ComparisonOperator,
)
from graphiti_core.utils.maintenance.graph_data_operations import clear_data
from graphiti_core.utils.bulk_utils import RawEpisode

# 載入內容預處理模組
from src.content_preprocessor import smart_chunk, should_chunk

# 載入新功能模組
from src.deduplication import check_episode_similarity, store_episode_embedding
from src.importance import update_access_metadata, get_stale_entities, cleanup_stale_entities
from src.hybrid_search import query_claude_mem

# ============================================================================
# 搜尋策略對照表（16 種 SearchConfig recipe）
# ============================================================================

SEARCH_RECIPES: Dict[str, SearchConfig] = {
    "combined_rrf": COMBINED_HYBRID_SEARCH_RRF,
    "combined_mmr": COMBINED_HYBRID_SEARCH_MMR,
    "combined_cross_encoder": COMBINED_HYBRID_SEARCH_CROSS_ENCODER,
    "edge_rrf": EDGE_HYBRID_SEARCH_RRF,
    "edge_mmr": EDGE_HYBRID_SEARCH_MMR,
    "edge_node_distance": EDGE_HYBRID_SEARCH_NODE_DISTANCE,
    "edge_episode_mentions": EDGE_HYBRID_SEARCH_EPISODE_MENTIONS,
    "edge_cross_encoder": EDGE_HYBRID_SEARCH_CROSS_ENCODER,
    "node_rrf": NODE_HYBRID_SEARCH_RRF,
    "node_mmr": NODE_HYBRID_SEARCH_MMR,
    "node_node_distance": NODE_HYBRID_SEARCH_NODE_DISTANCE,
    "node_episode_mentions": NODE_HYBRID_SEARCH_EPISODE_MENTIONS,
    "node_cross_encoder": NODE_HYBRID_SEARCH_CROSS_ENCODER,
    "community_rrf": COMMUNITY_HYBRID_SEARCH_RRF,
    "community_mmr": COMMUNITY_HYBRID_SEARCH_MMR,
    "community_cross_encoder": COMMUNITY_HYBRID_SEARCH_CROSS_ENCODER,
}

# MMR recipe 的 mmr_lambda 預設過偏多樣性（node/edge 預設 0.5、combined 甚至 1），
# 對「精確查找」傷害大：評估框架實測 node_mmr lambda=0.5 時 recall@5 僅 0.20，
# 調至 0.9（主要 relevance + 少量去冗餘）升至 0.87。統一設為 0.9。
_MMR_LAMBDA = 0.9
for _mmr_key in ("combined_mmr", "node_mmr", "edge_mmr", "community_mmr"):
    _mmr_recipe = SEARCH_RECIPES.get(_mmr_key)
    if _mmr_recipe is None:
        continue
    for _sub_cfg in (_mmr_recipe.node_config, _mmr_recipe.edge_config, _mmr_recipe.community_config):
        if _sub_cfg is not None and hasattr(_sub_cfg, "mmr_lambda"):
            _sub_cfg.mmr_lambda = _MMR_LAMBDA

# search_memory_facts 僅允許 edge_* 系列 recipe（其餘 recipe 不會產生 edges 結果）
_EDGE_SEARCH_RECIPES = {
    "edge_rrf",
    "edge_mmr",
    "edge_node_distance",
    "edge_episode_mentions",
    "edge_cross_encoder",
}

# 載入環境變數（明確指定 .env 路徑，避免 PM2/MCP 啟動時 cwd 不在專案根目錄）
load_dotenv(Path(__file__).resolve().parent / ".env", override=True)


# ============================================================================
# 背景任務資料結構
# ============================================================================


@dataclass
class MemoryTask:
    """背景記憶處理任務狀態。"""

    task_id: str
    name: str
    group_id: str
    status: str = "pending"  # pending, processing, completed, failed
    created_at: str = ""
    completed_at: Optional[str] = None
    result: Optional[dict] = None
    error: Optional[str] = None
    chunks_total: int = 0
    chunks_done: int = 0

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "name": self.name,
            "group_id": self.group_id,
            "status": self.status,
            "created_at": self.created_at,
            "completed_at": self.completed_at,
            "chunks_total": self.chunks_total,
            "chunks_done": self.chunks_done,
            "result": self.result,
            "error": self.error,
        }


# ============================================================================
# 全域變數
# ============================================================================

app_config: GraphitiConfig = None  # 應用程式配置
logger = None  # 日誌記錄器


def _srv_lang() -> str:
    """MCP 工具回應語言（依 SERVER_LANG 設定；未初始化時回退 zh-TW）。"""
    return app_config.server_lang if app_config else "zh-TW"


graphiti_instance = None  # Graphiti 實例快取
_init_lock = asyncio.Lock()  # 初始化鎖，防止並發競態
default_group_id: str = os.getenv("GROUP_ID", "default")  # 預設記憶分組 ID
_memory_tasks = get_task_store()  # 背景記憶任務儲存（SQLite 持久化）

# ============================================================================
# MCP 伺服器配置
# ============================================================================

GRAPHITI_MCP_INSTRUCTIONS = """
Graphiti 是一個基於知識圖譜的 AI 代理記憶服務。

主要功能：
1. add_memory_simple - 添加記憶（文字、訊息或 JSON）到知識圖譜
2. search_memory_nodes - 使用自然語言查詢搜索節點（實體），支援搜尋策略選擇
3. search_memory_facts - 搜索相關事實（實體間的關係），支援時間過濾
4. get_episodes - 獲取最近的記憶片段
5. delete_episode / delete_entity_edge - 刪除記憶或關係
6. get_entity_edge - 獲取特定實體邊的詳細資訊
7. get_status / test_connection - 檢查服務狀態
8. clear_graph - 清除圖資料庫

進階功能：
9. add_episode_bulk - 批量添加多條記憶（背景處理）
10. add_triplet - 直接添加結構化三元組（跳過 LLM，秒速完成）
11. build_communities - 社群檢測與聚類分析
12. advanced_search - 16 種搜尋策略的進階搜尋
13. check_conflicts - 偵測兩實體間的事實衝突
14. get_node_edges - 探索節點的所有關係
15. get_stale_memories - 查詢過時記憶
16. cleanup_stale_memories - 清理過時記憶（預設預覽模式）

每條資訊按 group_id 組織，讓您可以維護獨立的知識領域。
"""

# 建立 FastMCP 應用程式（app_config 尚未載入，直接從環境變數取得 provider）
_llm_provider = os.environ.get("LLM_PROVIDER", "ollama")
_service_name = f"graphiti-{_llm_provider}-memory"
mcp = FastMCP(_service_name, instructions=GRAPHITI_MCP_INSTRUCTIONS)


# ============================================================================
# 核心功能函數
# ============================================================================


async def initialize_graphiti() -> Graphiti:
    """
    初始化並返回 Graphiti 實例。

    使用快取機制和 asyncio.Lock 避免重複初始化和並發競態。

    Returns:
        Graphiti: 已初始化的 Graphiti 實例

    Raises:
        GraphitiMCPError: 當初始化失敗時拋出

    Note:
        - LLM 客戶端初始化失敗時會設為 None，不影響其他功能
        - 併發數量限制為 3 以避免 IndexError
        - 初始化時自動建立索引和約束
    """
    global graphiti_instance

    if graphiti_instance is not None:
        return graphiti_instance

    async with _init_lock:
        # Double-check：取得鎖後再次檢查（其他協程可能已完成初始化）
        if graphiti_instance is not None:
            return graphiti_instance

        start_time = time.time()
        log_operation_start("initialize_graphiti")

        try:
            # 初始化 LLM 客戶端（失敗時設為 None）
            llm_client = _create_llm_client()

            # 建立嵌入器（根據 embedding_provider 選擇，預設跟隨 llm_provider）
            if app_config.get_embedding_provider() == "glm":
                embedder = _create_glm_embedder(logging.getLogger("graphiti"))
            else:
                embedder = OllamaEmbedder(
                    model=app_config.embedder.model,
                    base_url=app_config.embedder.base_url,
                    dimensions=app_config.embedder.dimensions,
                )

            # 建立 Graphiti 實例
            max_coroutines = app_config.memory_performance.max_coroutines if app_config else 5
            graphiti_instance = Graphiti(
                uri=app_config.neo4j.uri,
                user=app_config.neo4j.user,
                password=app_config.neo4j.password,
                llm_client=llm_client,
                embedder=embedder,
                cross_encoder=_get_cross_encoder(),
                max_coroutines=max_coroutines,
            )

            # 確保索引和約束已建立（clear_graph 後重建）
            await graphiti_instance.build_indices_and_constraints()

            duration = time.time() - start_time
            log_operation_success("initialize_graphiti", duration)

            return graphiti_instance

        except Exception as e:
            graphiti_instance = None  # 確保失敗時不留殘留
            duration = time.time() - start_time
            log_operation_error("initialize_graphiti", e, duration=duration)

            if isinstance(e, GraphitiMCPError):
                raise
            raise handle_exception(e, "Graphiti 初始化失敗")


def _create_llm_client():
    """
    根據 LLM_PROVIDER 設定建立對應的 LLM 客戶端。

    支援的提供者：
        - "ollama"（預設）：使用 OptimizedOllamaClient，支援雙模型分流和 target_language
        - "groq"：使用 graphiti-core 內建的 GroqClient，適合高速推理
        - "glm"：智谱 AI（OpenAI 相容）
        - "openrouter"：OpenRouter 聚合各家模型（OpenAI 相容）
        - "deepseek"：DeepSeek 深度求索（OpenAI 相容，無 Embedding，需搭配 Ollama/GLM 嵌入器）

    Returns:
        LLMClient: 成功時返回客戶端實例
        None: 初始化失敗時返回 None
    """
    provider = app_config.llm_provider
    glog = logging.getLogger("graphiti")

    try:
        if provider == "glm":
            return _create_glm_client(glog)
        elif provider == "groq":
            return _create_groq_client(glog)
        elif provider == "openrouter":
            return _create_openrouter_client(glog)
        elif provider == "deepseek":
            return _create_deepseek_client(glog)
        else:
            return _create_ollama_client(glog)
    except Exception as e:
        glog.warning(f"LLM 客戶端初始化失敗 (provider={provider})，使用 None: {e}")
        return None


def _resolve_reranker_llm_target(ce_cfg):
    """
    決定 LLM reranker 的 (model, base_url, api_key)。

    cross_encoder.* 明確設定優先，否則沿用當前 LLM_PROVIDER 的設定，
    讓「用現有 provider 做重排」開箱即用。
    """
    provider = app_config.llm_provider
    provider_cfg = {
        "glm": app_config.glm,
        "groq": getattr(app_config, "groq", None),
        "openrouter": app_config.openrouter,
        "deepseek": app_config.deepseek,
        "ollama": app_config.ollama,
    }.get(provider)

    model = ce_cfg.model or getattr(provider_cfg, "model", None)
    base_url = ce_cfg.base_url or getattr(provider_cfg, "base_url", None)
    api_key = ce_cfg.api_key or getattr(provider_cfg, "api_key", None)

    # Ollama 的 base_url（http://host:11434）需補 /v1 才是 OpenAI 相容端點
    if provider == "ollama" and base_url and not base_url.rstrip("/").endswith("/v1"):
        base_url = base_url.rstrip("/") + "/v1"

    return model, base_url, api_key


def _create_cross_encoder():
    """
    建立 cross-encoder（reranker）客戶端並注入 Graphiti。

    依 CROSS_ENCODER_PROVIDER（config.cross_encoder.provider）路由：
      - "llm": LLMRerankerClient，沿用或覆寫主 LLM provider 的 model/base_url/api_key
      - "bge": 本地 BAAI/bge-reranker-v2-m3（需 sentence-transformers）
      - "none"（預設）或任何初始化失敗：PassthroughCrossEncoder（no-op，永不拋錯）

    若不注入，graphiti-core 會 fallback 為 OpenAIRerankerClient(model='gpt-4.1-nano')
    並打向本機 Ollama，因模型不存在且不支援 logprobs 而在 rank() 時拋錯、搜尋失敗。
    """
    glog = logging.getLogger("graphiti")
    ce_cfg = getattr(app_config, "cross_encoder", None)
    provider = getattr(ce_cfg, "provider", "none") if ce_cfg else "none"

    try:
        if provider == "bge":
            client = make_bge_reranker(
                max_length=ce_cfg.bge_max_length,
                fp16=ce_cfg.bge_fp16,
                idle_unload_sec=ce_cfg.bge_idle_unload_sec,
            )
            if client is not None:
                glog.info("Cross-encoder: 使用本地 BGE reranker (BAAI/bge-reranker-v2-m3)")
                return client
            glog.warning("Cross-encoder: BGE 不可用，降級為 Passthrough（搜尋走 RRF）")
            return PassthroughCrossEncoder()

        if provider == "llm":
            model, base_url, api_key = _resolve_reranker_llm_target(ce_cfg)
            if not model:
                glog.warning("Cross-encoder: 無法決定 LLM 重排模型，降級為 Passthrough")
                return PassthroughCrossEncoder()
            glog.info(f"Cross-encoder: 使用 LLM reranker (model={model}, base_url={base_url})")
            return LLMRerankerClient(
                model=model, base_url=base_url, api_key=api_key, top_n=ce_cfg.top_n
            )
    except Exception as e:
        glog.warning(f"Cross-encoder 初始化失敗，降級為 Passthrough: {e}")
        return PassthroughCrossEncoder()

    # provider == "none" 或未知 → 安全 no-op
    return PassthroughCrossEncoder()


def _create_ollama_client(glog) -> Optional[OptimizedOllamaClient]:
    """建立 Ollama LLM 客戶端。"""
    small_model = app_config.ollama.small_model or app_config.ollama.model
    llm_config = LLMConfig(
        base_url=app_config.ollama.base_url,
        model=app_config.ollama.model,
        small_model=small_model,
        temperature=app_config.ollama.temperature,
    )
    client = OptimizedOllamaClient(
        config=llm_config,
        target_language=app_config.ollama.target_language,
    )
    lang_info = f", 目標語言: {app_config.ollama.target_language}" if app_config.ollama.target_language else ""
    glog.info(
        f"LLM 客戶端初始化成功 [Ollama] (主模型: {app_config.ollama.model}, "
        f"小模型: {small_model}{lang_info})"
    )
    return client


def _create_groq_client(glog):
    """建立 Groq LLM 客戶端。"""
    if not GROQ_AVAILABLE:
        raise ImportError("groq 套件未安裝，請執行: uv add groq")

    groq_cfg = app_config.groq
    if not groq_cfg.api_key:
        raise ValueError("GROQ_API_KEY 未設定")

    llm_config = LLMConfig(
        api_key=groq_cfg.api_key,
        model=groq_cfg.model,
        temperature=groq_cfg.temperature,
        max_tokens=groq_cfg.max_tokens,
    )
    client = GroqClient(config=llm_config)
    glog.info(
        f"LLM 客戶端初始化成功 [Groq] (模型: {groq_cfg.model}, "
        f"max_tokens: {groq_cfg.max_tokens})"
    )
    return client


def _create_glm_client(glog):
    """建立 GLM（智谱 AI）LLM 客戶端，使用 OpenAI 相容 API。"""
    if not GLM_AVAILABLE:
        raise ImportError("openai 套件未安裝")

    glm_cfg = app_config.glm
    if not glm_cfg.api_key:
        raise ValueError("GLM_API_KEY 未設定")

    llm_config = LLMConfig(
        api_key=glm_cfg.api_key,
        base_url=glm_cfg.base_url,
        model=glm_cfg.model,
        temperature=glm_cfg.temperature,
        max_tokens=glm_cfg.max_tokens,
    )
    client = GlmClient(config=llm_config)
    glog.info(
        f"LLM 客戶端初始化成功 [GLM] (模型: {glm_cfg.model}, "
        f"base_url: {glm_cfg.base_url})"
    )
    return client


def _create_glm_embedder(glog):
    """建立 GLM Embedding 客戶端，使用 OpenAI 相容 API。"""
    if not GLM_AVAILABLE:
        raise ImportError("openai 套件未安裝")

    glm_cfg = app_config.glm
    embedder_config = OpenAIEmbedderConfig(
        embedding_model=glm_cfg.embedding_model,
        api_key=glm_cfg.api_key,
        base_url=glm_cfg.base_url,
        embedding_dim=glm_cfg.embedding_dimensions,
    )
    embedder = OpenAIEmbedder(config=embedder_config)
    glog.info(
        f"Embedder 初始化成功 [GLM] (模型: {glm_cfg.embedding_model}, "
        f"維度: {glm_cfg.embedding_dimensions})"
    )
    return embedder


def _create_openrouter_client(glog):
    """建立 OpenRouter LLM 客戶端，使用 OpenAI 相容 API。"""
    if not OPENROUTER_AVAILABLE:
        raise ImportError("openai 套件未安裝")

    or_cfg = app_config.openrouter
    if not or_cfg.api_key:
        raise ValueError("OPENROUTER_API_KEY 未設定")

    llm_config = LLMConfig(
        api_key=or_cfg.api_key,
        base_url=or_cfg.base_url,
        model=or_cfg.model,
        temperature=or_cfg.temperature,
        max_tokens=or_cfg.max_tokens,
    )
    client = OpenRouterClient(config=llm_config)
    glog.info(
        f"LLM 客戶端初始化成功 [OpenRouter] (模型: {or_cfg.model}, "
        f"base_url: {or_cfg.base_url})"
    )
    return client


def _create_deepseek_client(glog):
    """建立 DeepSeek LLM 客戶端，使用 OpenAI 相容 API。"""
    if not DEEPSEEK_AVAILABLE:
        raise ImportError("openai 套件未安裝")

    ds_cfg = app_config.deepseek
    if not ds_cfg.api_key:
        raise ValueError("DEEPSEEK_API_KEY 未設定")

    llm_config = LLMConfig(
        api_key=ds_cfg.api_key,
        base_url=ds_cfg.base_url,
        model=ds_cfg.model,
        temperature=ds_cfg.temperature,
        max_tokens=ds_cfg.max_tokens,
    )
    client = DeepSeekClient(config=llm_config)
    glog.info(
        f"LLM 客戶端初始化成功 [DeepSeek] (模型: {ds_cfg.model}, "
        f"base_url: {ds_cfg.base_url})"
    )
    return client


# ============================================================================
# 輔助函數
# ============================================================================


# 候選池放大：搜尋時抓取比 max_results 更多的候選供 reranker 重排，回傳前再截斷。
# graphiti-core 各 sub-search 實際抓取 2×config.limit，故放大 config.limit 即放大候選池。
_CANDIDATE_POOL_MULTIPLIER = 3
_CANDIDATE_POOL_MIN = 20
_CANDIDATE_POOL_CAP = 100


def _candidate_pool_limit(max_results: int) -> int:
    """計算放大後的候選池大小（供 reranker 重排），上限 _CANDIDATE_POOL_CAP。"""
    return min(
        max(max_results * _CANDIDATE_POOL_MULTIPLIER, _CANDIDATE_POOL_MIN),
        _CANDIDATE_POOL_CAP,
    )


def _apply_search_tuning(
    config: SearchConfig,
    reranker_min_score: Optional[float] = None,
    sim_min_score: Optional[float] = None,
    mmr_lambda: Optional[float] = None,
) -> SearchConfig:
    """將可選的搜尋調參套用到 SearchConfig 及其各 sub-config（None 表不覆寫）。"""
    if reranker_min_score is not None:
        config.reranker_min_score = reranker_min_score
    for sub in (
        config.node_config,
        config.edge_config,
        config.episode_config,
        config.community_config,
    ):
        if sub is None:
            continue
        if sim_min_score is not None and hasattr(sub, "sim_min_score"):
            sub.sim_min_score = sim_min_score
        if mmr_lambda is not None and hasattr(sub, "mmr_lambda"):
            sub.mmr_lambda = mmr_lambda
    return config


def _get_access_count(item: Any) -> int:
    """從節點/邊物件取 access_count（可能位於屬性或 attributes dict）。"""
    ac = getattr(item, "access_count", None)
    if ac is None:
        ac = (getattr(item, "attributes", {}) or {}).get("access_count", 0)
    try:
        return int(ac or 0)
    except (TypeError, ValueError):
        return 0


def _apply_importance_boost(items: list) -> list:
    """依 access_count 對搜尋結果做穩定的重要性加權微調。

    以初篩/重排名次為主序，高存取次數的項目微幅提前（幅度由 importance_weight
    控制）。enable_importance_tracking 關閉或 importance_weight<=0 時不調整。
    這讓既有的存取追蹤資料（過去只寫不讀）實際回饋到搜尋排序。
    """
    if not items or not app_config or not app_config.enable_importance_tracking:
        return items
    weight = getattr(app_config, "importance_weight", 0) or 0
    if weight <= 0:
        return items
    indexed = list(enumerate(items))
    # 名次越小越前；access_count 越高，扣分越多 → 越往前。stable sort 保留同分原序。
    indexed.sort(key=lambda pair: pair[0] - _get_access_count(pair[1]) * weight)
    return [item for _, item in indexed]


# cross-encoder 單例：Graphiti 本體與 post-retrieval 重排必須共用同一個實例，
# 各自建立會把 BGE 模型載入兩份（每份 1–2GB）。依 provider 快取，provider 變更時重建。
_cross_encoder_cache: dict = {"client": None, "provider": None}


def _get_cross_encoder():
    """取得共用的 cross-encoder 實例（含 Passthrough）。"""
    ce_cfg = getattr(app_config, "cross_encoder", None)
    provider = getattr(ce_cfg, "provider", "none") if ce_cfg else "none"
    if _cross_encoder_cache["client"] is None or _cross_encoder_cache["provider"] != provider:
        _cross_encoder_cache["client"] = _create_cross_encoder()
        _cross_encoder_cache["provider"] = provider
    return _cross_encoder_cache["client"]


def _get_search_reranker():
    """取得 post-rerank 用的重排器；provider=none 或為 Passthrough 時回 None（不重排）。"""
    ce_cfg = getattr(app_config, "cross_encoder", None)
    provider = getattr(ce_cfg, "provider", "none") if ce_cfg else "none"
    if provider == "none":
        return None
    client = _get_cross_encoder()
    if isinstance(client, PassthroughCrossEncoder):
        return None
    # 本地模型載入失敗冷卻中：視同未啟用，搜尋直接走 RRF 原序
    if not getattr(client, "available", True):
        return None
    return client


def _rerank_passage(item: Any, kind: str) -> str:
    """從節點/邊取出供 cross-encoder 評分的文字。"""
    if kind == "edge":
        return (getattr(item, "fact", "") or getattr(item, "name", "") or "").strip()
    name = getattr(item, "name", "") or ""
    summary = getattr(item, "summary", "") or ""
    return f"{name}: {summary}".strip() if summary else name.strip()


async def _apply_rerank(query: str, items: list, kind: str = "node") -> list:
    """對放大的候選池用 cross-encoder 依 query 相關性做 post-retrieval 重排。

    插在「RRF 候選池 → 截斷 top_k」之間：把池中相關但被初篩排在後段的候選往前
    拉，配合放大的候選池可同時提升 recall@k 與 MRR。僅在配置真實 reranker
    （cross_encoder.provider=bge/llm）時生效；未啟用、項目過少或任何失敗都回原序，
    確保搜尋永不因重排崩潰。
    """
    reranker = _get_search_reranker()
    if reranker is None or len(items) <= 1:
        return items
    try:
        passages = [_rerank_passage(it, kind) for it in items]
        ranked = await reranker.rank(query, passages)  # [(passage, score)] 由高到低
        # 依 passage 貪婪映射回 item（entity 摘要近乎唯一；重複 passage 以原序消化）
        buckets: dict = {}
        for idx, p in enumerate(passages):
            buckets.setdefault(p, []).append(idx)
        order: list = []
        for passage, _score in ranked:
            lst = buckets.get(passage)
            if lst:
                order.append(lst.pop(0))
        # 保險：補上任何未被 rank 回傳的 index（保持原相對順序）
        seen = set(order)
        order.extend(i for i in range(len(items)) if i not in seen)
        return [items[i] for i in order]
    except Exception as e:
        logging.getLogger("graphiti").warning(f"post-rerank 失敗，保留原序：{e}")
        return items


def _normalize_query(query: str) -> str:
    """輕量 query 正規化（不改變語義）：全形 ASCII 轉半形、壓縮多餘空白。

    讓「ＡＰＩ」與 "API"、中英間多餘空白等表面差異不影響召回。零成本、總是啟用。
    """
    if not query:
        return query
    chars = []
    for ch in query:
        code = ord(ch)
        if code == 0x3000:  # 全形空格
            chars.append(" ")
        elif 0xFF01 <= code <= 0xFF5E:  # 全形 ASCII → 半形
            chars.append(chr(code - 0xFEE0))
        else:
            chars.append(ch)
    return re.sub(r"\s+", " ", "".join(chars)).strip()


class _QueryExpansion(BaseModel):
    keywords: List[str]


async def _expand_query(query: str, graphiti: Graphiti) -> str:
    """用 LLM 產生語義相關的補充關鍵詞（同義詞、中英對照），附加到原 query 提升召回。

    預設關閉（enable_query_expansion）。單次 LLM 呼叫，失敗時退回原 query，不影響搜尋。
    """
    if not query or not (app_config and getattr(app_config, "enable_query_expansion", False)):
        return query
    llm = getattr(graphiti, "llm_client", None)
    if llm is None:
        return query
    try:
        from graphiti_core.prompts.models import Message

        n = getattr(app_config, "query_expansion_terms", 5) or 5
        messages = [
            Message(
                role="system",
                content=(
                    "You expand search queries for a knowledge-graph retrieval system. "
                    "Produce semantically related keywords (synonyms, English/Chinese "
                    "equivalents, closely related terms) that improve recall. Keep them "
                    "tightly relevant; do not drift to unrelated topics."
                ),
            ),
            Message(
                role="user",
                content=(
                    f"Query: {query}\n"
                    f"Return up to {n} additional keywords or short phrases as a JSON "
                    'object: {"keywords": [...]}.'
                ),
            ),
        ]
        result = await llm.generate_response(messages, response_model=_QueryExpansion)
        kws = result.get("keywords", []) if isinstance(result, dict) else []
        kws = [k.strip() for k in kws if isinstance(k, str) and k.strip()][:n]
        if kws:
            expanded = f"{query} {' '.join(kws)}"
            logger.debug(f"query expansion: '{query}' -> '{expanded}'")
            return expanded
    except Exception as e:
        logger.warning(f"query expansion 失敗，使用原 query：{e}")
    return query


def _build_search_filters(
    node_labels: Optional[List[str]] = None,
    edge_types: Optional[List[str]] = None,
    created_after: Optional[str] = None,
    created_before: Optional[str] = None,
    only_valid: bool = False,
    valid_after: Optional[str] = None,
    valid_before: Optional[str] = None,
) -> SearchFilters:
    """
    建構 SearchFilters 物件。

    接受簡化的參數，內部轉換為 graphiti-core 的 DateFilter 格式。

    Args:
        node_labels: 節點標籤過濾
        edge_types: 邊類型過濾
        created_after: ISO datetime，只搜尋此時間之後建立的
        created_before: ISO datetime，只搜尋此時間之前建立的
        only_valid: 僅搜尋未失效的事實
        valid_after: ISO datetime，只搜尋事實生效時間於此之後的
        valid_before: ISO datetime，只搜尋事實生效時間於此之前的

    Returns:
        SearchFilters: 建構好的過濾器
    """

    def _range_filters(after: Optional[str], before: Optional[str]):
        conditions = []
        if after:
            dt = datetime.fromisoformat(after.replace("Z", "+00:00"))
            conditions.append(DateFilter(
                date=dt, comparison_operator=ComparisonOperator.greater_than_equal
            ))
        if before:
            dt = datetime.fromisoformat(before.replace("Z", "+00:00"))
            conditions.append(DateFilter(
                date=dt, comparison_operator=ComparisonOperator.less_than_equal
            ))
        return [conditions] if conditions else None

    created_at_filters = _range_filters(created_after, created_before)
    valid_at_filters = _range_filters(valid_after, valid_before)
    invalid_at_filters = None
    if only_valid:
        invalid_at_filters = [[DateFilter(
            date=None, comparison_operator=ComparisonOperator.is_null
        )]]

    return SearchFilters(
        node_labels=node_labels,
        edge_types=edge_types,
        created_at=created_at_filters,
        valid_at=valid_at_filters,
        invalid_at=invalid_at_filters,
    )


def _simplify_community_node(node: Any) -> dict:
    """簡化社群節點資訊。"""
    return {
        "uuid": str(getattr(node, "uuid", "")),
        "name": getattr(node, "name", ""),
        "summary": getattr(node, "summary", "")[:300],
        "group_id": getattr(node, "group_id", ""),
        "created_at": format_timestamp(getattr(node, "created_at", "")),
    }


def _simplify_search_results(results: SearchResults) -> dict:
    """將 SearchResults 轉為簡化的 dict。"""
    return {
        "nodes": [_simplify_node(n) for n in (results.nodes or [])],
        "edges": [_simplify_edge(e) for e in (results.edges or [])],
        "episodes": [
            {
                "name": getattr(ep, "name", ""),
                "content": getattr(ep, "content", "")[:500],
                "uuid": str(getattr(ep, "uuid", "")),
                "group_id": getattr(ep, "group_id", ""),
                "created_at": format_timestamp(getattr(ep, "created_at", "")),
            }
            for ep in (results.episodes or [])
        ],
        "communities": [_simplify_community_node(c) for c in (results.communities or [])],
    }


# ============================================================================
# MCP 工具函數
# ============================================================================


@mcp.tool()
async def add_memory_simple(
    name: str,
    episode_body: str,
    group_id: Optional[str] = None,
    source_description: str = "MCP Server",
    source: str = "text",
    episode_uuid: Optional[str] = None,
    use_safe_mode: bool = False,
    background: bool = False,
    excluded_entity_types: Optional[List[str]] = None,
    force: bool = False,
    fallback_to_safe: bool = True,
) -> dict:
    """
    添加記憶到知識圖譜。

    支援兩種模式：
    - 完整模式（預設）：使用完整流程，包含實體提取和關係建立，記憶可被搜尋
    - 安全模式：直接建立節點，跳過實體提取，速度快但記憶無法被搜尋

    效能優化：
    - 長文本自動切分為多段處理，減少每段 LLM 呼叫次數
    - 支援背景非同步處理（background=True），立刻返回 task_id
    - 可排除不需要的實體類型以減少提取量

    Args:
        name: 記憶片段的名稱
        episode_body: 記憶片段的內容（source='json' 時應為 JSON 字串）
        group_id: 記憶分組 ID，用於組織不同領域的記憶
        source_description: 來源描述
        source: 來源類型 ('text', 'json', 'message')
        episode_uuid: 可選的記憶片段 UUID
        use_safe_mode: 是否使用安全模式
        background: 是否在背景非同步處理（立刻返回 task_id）
        excluded_entity_types: 排除的實體類型列表，減少不需要的實體提取
        force: 跳過去重檢查，強制添加
        fallback_to_safe: 完整模式失敗時是否自動降級為 safe 模式（預設 True）。
            設為 False 則寧可回報失敗，也不寫出不可搜尋的記憶（避免靜默 recall 損失）

    Returns:
        dict: 包含操作結果的字典
            - success: 是否成功
            - message: 結果訊息
            - uuid: 記憶片段 UUID
            - processing_time: 處理時間
            - method: 使用的方法
            - task_id: （僅 background=True）背景任務 ID
    """
    # 使用環境變數的預設 group_id
    if group_id is None:
        group_id = default_group_id

    # 去重檢查（完整模式、非背景、非強制時）
    if (not force and not use_safe_mode and not background
            and app_config and app_config.enable_deduplication):
        try:
            graphiti = await initialize_graphiti()
            dup_result = await check_episode_similarity(
                driver=graphiti.driver,
                embedder=graphiti.embedder,
                content=episode_body,
                group_id=group_id,
                threshold=app_config.cosine_similarity_threshold,
            )
            if dup_result.is_duplicate:
                return {
                    "success": False,
                    "message": t("memory.duplicate_detected", _srv_lang(), detail=dup_result.message),
                    "duplicate": True,
                    "max_similarity": dup_result.max_similarity,
                    "similar_episode_uuid": dup_result.similar_episode_uuid,
                    "similar_episode_name": dup_result.similar_episode_name,
                    "note": t("memory.note_force", _srv_lang()),
                }
        except Exception as e:
            logger.warning(f"去重檢查失敗，繼續添加: {e}")

    # 背景模式：建立 task 後立刻返回
    if background:
        task_id = str(uuid_mod.uuid4())[:8]
        task = MemoryTask(
            task_id=task_id,
            name=name,
            group_id=group_id,
            status="pending",
            created_at=format_timestamp(datetime.now(timezone.utc)),
        )
        _memory_tasks[task_id] = task

        asyncio.create_task(
            _background_add_memory(
                task, name, episode_body, group_id, source_description,
                source, episode_uuid, use_safe_mode, excluded_entity_types,
                fallback_to_safe,
            )
        )

        return {
            "success": True,
            "message": t("memory.queued_background", _srv_lang(), name=name),
            "task_id": task_id,
            "method": "background",
            "note": t("task.note_query_status", _srv_lang()),
        }

    # 同步模式
    return await _sync_add_memory(
        name, episode_body, group_id, source_description,
        source, episode_uuid, use_safe_mode, excluded_entity_types,
        fallback_to_safe,
    )


async def _sync_add_memory(
    name: str,
    episode_body: str,
    group_id: str,
    source_description: str,
    source: str,
    episode_uuid: Optional[str],
    use_safe_mode: bool,
    excluded_entity_types: Optional[List[str]],
    fallback_to_safe: bool = True,
) -> dict:
    """同步執行記憶添加。"""
    start_time = time.time()
    log_operation_start("add_memory", name=name[:50], source=source)

    try:
        graphiti = await initialize_graphiti()
        episode_type = _parse_episode_type(source)

        if use_safe_mode:
            return await _add_memory_safe_mode(
                graphiti, name, episode_body, group_id, source_description, source, start_time
            )
        else:
            try:
                return await _add_memory_full_mode(
                    graphiti, name, episode_body, group_id, source_description,
                    episode_type, episode_uuid, source, start_time,
                    excluded_entity_types=excluded_entity_types,
                )
            except Exception as full_err:
                import traceback
                logger.warning(
                    f"完整模式失敗: {str(full_err)[:200]}"
                )
                logger.warning(f"完整模式 traceback:\n{traceback.format_exc()}")
                if not fallback_to_safe:
                    # 呼叫端要求寧可失敗也不接受不可搜尋的降級結果
                    duration = time.time() - start_time
                    log_operation_error("add_memory", full_err, duration=duration)
                    return create_error_response(
                        CommonErrors.operation_failed("add_memory", str(full_err)),
                        f"完整模式失敗且已停用 safe 降級（fallback_to_safe=False），未寫入: {full_err}",
                    )
                safe_result = await _add_memory_safe_mode(
                    graphiti, name, episode_body, group_id,
                    source_description, source, start_time
                )
                safe_result["mode_used"] = "safe"
                safe_result["fallback_reason"] = str(full_err)[:200]
                safe_result["searchable"] = False
                safe_result["note"] = "完整模式失敗，已自動降級到安全模式保底（此記憶不可被向量搜尋，可用 tools/reindex_episodic.py 補建）"
                return safe_result

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("add_memory", e, duration=duration)
        return create_error_response(
            CommonErrors.operation_failed("add_memory", str(e)),
            f"記憶添加過程中發生錯誤: {e}",
        )


async def _background_add_memory(
    task: MemoryTask,
    name: str,
    episode_body: str,
    group_id: str,
    source_description: str,
    source: str,
    episode_uuid: Optional[str],
    use_safe_mode: bool,
    excluded_entity_types: Optional[List[str]],
    fallback_to_safe: bool = True,
) -> None:
    """背景執行記憶添加任務。"""
    task.status = "processing"
    try:
        result = await _sync_add_memory(
            name, episode_body, group_id, source_description,
            source, episode_uuid, use_safe_mode, excluded_entity_types,
            fallback_to_safe,
        )
        task.result = result
        task.status = "completed" if result.get("success") else "failed"
        task.error = result.get("error") if not result.get("success") else None
    except Exception as e:
        task.status = "failed"
        task.error = str(e)[:500]
        logger.error(f"背景任務 {task.task_id} 失敗: {e}")
    finally:
        task.completed_at = datetime.now(timezone.utc).isoformat()
        await _memory_tasks.put(task)


def _parse_episode_type(source: str) -> EpisodeType:
    """
    解析來源類型字串為 EpisodeType 列舉。

    Args:
        source: 來源類型字串

    Returns:
        EpisodeType: 對應的列舉值，無效時返回 text
    """
    try:
        return EpisodeType[source.lower()]
    except (KeyError, AttributeError):
        logger.warning(f"未知的 source 類型 '{source}'，使用 'text' 作為預設")
        return EpisodeType.text


async def _add_memory_safe_mode(
    graphiti: Graphiti,
    name: str,
    content: str,
    group_id: str,
    source_description: str,
    source: str,
    start_time: float,
) -> dict:
    """
    使用安全模式添加記憶（跳過實體提取）。

    Args:
        graphiti: Graphiti 實例
        name: 記憶名稱
        content: 記憶內容
        group_id: 分組 ID
        source_description: 來源描述
        source: 來源類型
        start_time: 開始時間（用於計算處理時間）

    Returns:
        dict: 操作結果
    """
    from src.safe_memory_add import safe_add_memory

    result = await safe_add_memory(
        graphiti,
        name=name,
        content=content,
        group_id=group_id,
        source_description=source_description,
    )

    duration = time.time() - start_time

    if result["success"]:
        log_operation_success("add_memory_safe", duration, name=name)
        return {
            "success": True,
            "message": t("memory.added", _srv_lang(), name=name),
            "uuid": result["uuid"],
            "group_id": group_id,
            "source": source,
            "processing_time": f"{duration:.2f}s",
            "method": "safe_direct_node_creation",
            "searchable": False,
            "note": t("memory.note_safe_mode", _srv_lang()),
        }
    else:
        log_operation_error("add_memory_safe", Exception(result["error"]), duration=duration)
        return create_error_response(
            CommonErrors.operation_failed("add_memory_safe", result["error"]),
            t("memory.add_safe_failed", _srv_lang(), reason=result['error']),
        )


async def _add_memory_full_mode(
    graphiti: Graphiti,
    name: str,
    episode_body: str,
    group_id: str,
    source_description: str,
    episode_type: EpisodeType,
    episode_uuid: Optional[str],
    source: str,
    start_time: float,
    excluded_entity_types: Optional[List[str]] = None,
) -> dict:
    """
    使用完整模式添加記憶（包含實體提取）。

    長文本會自動切分為多段循序處理，減少每段的 LLM 呼叫次數。

    Args:
        graphiti: Graphiti 實例
        name: 記憶名稱
        episode_body: 記憶內容
        group_id: 分組 ID
        source_description: 來源描述
        episode_type: 記憶類型
        episode_uuid: 可選的 UUID
        source: 來源類型字串
        start_time: 開始時間
        excluded_entity_types: 排除的實體類型列表

    Returns:
        dict: 操作結果
    """
    # 準備 add_episode 的額外參數
    add_episode_kwargs: dict[str, Any] = {}
    if excluded_entity_types:
        # graphiti-core add_episode 的參數名為 excluded_entity_types（list[str]）；
        # 誤用 entity_types（需 dict）會在 validate_entity_types 觸發 AttributeError
        # 並被外層 except 靜默降級為 safe_mode（寫出不可搜尋的 EpisodicNode）。
        add_episode_kwargs["excluded_entity_types"] = excluded_entity_types

    # 取得切分配置
    chunk_threshold = 800
    max_chunk_size = 600
    if app_config and hasattr(app_config, "memory_performance"):
        chunk_threshold = app_config.memory_performance.chunk_threshold
        max_chunk_size = app_config.memory_performance.max_chunk_size

    # 智慧切分
    chunk_result = smart_chunk(episode_body, max_chunk_size=max_chunk_size, threshold=chunk_threshold)

    if not chunk_result.was_chunked:
        # 不需切分，直接處理
        result = await graphiti.add_episode(
            name=name,
            episode_body=episode_body,
            source_description=source_description,
            source=episode_type,
            group_id=group_id,
            reference_time=datetime.now(timezone.utc),
            uuid=episode_uuid,
            **add_episode_kwargs,
        )

        # 為新 Episodic 補存 content 嵌入（供去重比對），fire-and-forget 不阻塞
        episode = getattr(result, "episode", None)
        if episode is not None:
            asyncio.create_task(store_episode_embedding(
                graphiti.driver, graphiti.embedder, episode.uuid, episode_body
            ))

        duration = time.time() - start_time
        log_operation_success("add_memory_full", duration, name=name)

        return {
            "success": True,
            "message": t("memory.added_full", _srv_lang(), name=name),
            "uuid": episode_uuid or "auto-generated",
            "group_id": group_id,
            "source": source,
            "processing_time": f"{duration:.2f}s",
            "method": "full_entity_extraction",
            "searchable": True,
            "note": t("memory.note_full_mode", _srv_lang()),
        }

    # 切分後使用 add_episode_bulk 批量並發處理
    total_chunks = len(chunk_result.chunks)
    logger.info(f"內容已切分為 {total_chunks} 段，使用 bulk 模式並發處理")

    now = datetime.now(timezone.utc)
    raw_episodes = [
        RawEpisode(
            name=f"{name} (part {i}/{total_chunks})",
            content=chunk,
            source_description=source_description,
            source=episode_type,
            reference_time=now,
        )
        for i, chunk in enumerate(chunk_result.chunks, 1)
    ]

    bulk_result = await graphiti.add_episode_bulk(
        bulk_episodes=raw_episodes,
        group_id=group_id,
        **add_episode_kwargs,
    )

    # 為新 Episodic 補存 content 嵌入（供去重比對），fire-and-forget 不阻塞
    bulk_episodes_out = getattr(bulk_result, "episodes", None) or []
    for ep, chunk in zip(bulk_episodes_out, chunk_result.chunks):
        asyncio.create_task(store_episode_embedding(
            graphiti.driver, graphiti.embedder, ep.uuid, chunk
        ))

    duration = time.time() - start_time
    log_operation_success("add_memory_full_chunked", duration, name=name, chunks=total_chunks)

    return {
        "success": True,
        "message": t("memory.added_full_chunked", _srv_lang(), name=name, count=total_chunks),
        "uuid": episode_uuid or "auto-generated",
        "group_id": group_id,
        "source": source,
        "processing_time": f"{duration:.2f}s",
        "method": "full_entity_extraction_chunked_bulk",
        "chunks": total_chunks,
        "searchable": True,
        "note": t("memory.note_chunked", _srv_lang(), count=total_chunks),
    }


@mcp.tool()
async def get_memory_task_status(task_id: str) -> dict:
    """
    查詢背景記憶處理任務的狀態。

    當使用 add_memory_simple(background=True) 時，會返回 task_id，
    可用此工具追蹤處理進度。

    Args:
        task_id: 背景任務 ID

    Returns:
        dict: 任務狀態資訊
            - task_id: 任務 ID
            - status: pending / processing / completed / failed
            - result: 完成時的結果
            - error: 失敗時的錯誤訊息
    """
    task = _memory_tasks.get(task_id)
    if not task:
        return {
            "success": False,
            "error": t("task.not_found", _srv_lang(), task_id=task_id),
            "available_tasks": list(_memory_tasks.keys())[-10:],
        }
    return {"success": True, **task.to_dict()}


@mcp.tool()
async def search_memory_nodes(
    query: str,
    max_nodes: int = 10,
    group_ids: Optional[List[str]] = None,
    entity_types: Optional[List[str]] = None,
    search_recipe: Optional[str] = None,
    created_after: Optional[str] = None,
    created_before: Optional[str] = None,
    reranker_min_score: Optional[float] = None,
    sim_min_score: Optional[float] = None,
    mmr_lambda: Optional[float] = None,
) -> dict:
    """
    搜索記憶節點（實體）。

    使用混合搜索策略（向量搜索 + 關鍵字搜索）尋找相關的實體節點。

    Args:
        query: 搜尋關鍵字或自然語言查詢
        max_nodes: 返回節點的最大數量（上限 50）
        group_ids: 用於篩選的分組 ID 列表
        entity_types: 用於篩選的實體類型列表
            例如: ["Person", "Organization", "Location"]
        search_recipe: 搜尋策略名稱，可選值：
            node_rrf, node_mmr, node_node_distance,
            node_episode_mentions, node_cross_encoder
        created_after: ISO datetime，只搜尋此時間之後建立的節點
        created_before: ISO datetime，只搜尋此時間之前建立的節點
        reranker_min_score: 重排分數下限（0-1），低於此分數的結果被過濾
        sim_min_score: 向量相似度下限（0-1），調高可提升 precision
        mmr_lambda: MMR 多樣性係數（0-1，僅 *_mmr recipe 生效；越低越多樣）

    Returns:
        dict: 包含搜索結果的字典
            - nodes: 符合條件的節點列表
            - query: 原始查詢
            - filters: 使用的篩選條件
            - duration: 搜索耗時
    """
    start_time = time.time()
    log_operation_start("search_nodes", query=query[:50])

    try:
        graphiti = await initialize_graphiti()

        # query 前處理：正規化（總是）+ 可選 LLM 展開
        query = _normalize_query(query)
        query = await _expand_query(query, graphiti)

        # 建立搜索過濾器
        search_filters = _build_search_filters(
            node_labels=entity_types,
            created_after=created_after,
            created_before=created_before,
        )

        # 配置搜索參數
        if search_recipe and search_recipe in SEARCH_RECIPES:
            search_config = SEARCH_RECIPES[search_recipe].model_copy(deep=True)
        else:
            search_config = NODE_HYBRID_SEARCH_RRF.model_copy(deep=True)
        # 放大候選池供 reranker 重排，回傳前再截斷至 max_nodes
        top_k = min(max_nodes, 50)
        search_config.limit = _candidate_pool_limit(top_k)
        _apply_search_tuning(search_config, reranker_min_score, sim_min_score, mmr_lambda)

        # 執行搜索
        search_results = await graphiti.search_(
            query=query,
            config=search_config,
            group_ids=group_ids or [],
            search_filter=search_filters,
        )

        # 候選池：先 cross-encoder post-rerank（依 query 相關性，把池中相關項往前拉），
        # 再依重要性（access_count）微調，最後截斷至 top_k。
        # 實測 BGE post-rerank 使 node recall@10 0.808→0.949、MRR 0.460→0.819。
        candidate_nodes = search_results.nodes or []
        if getattr(getattr(app_config, "cross_encoder", None), "rerank_search", False):
            candidate_nodes = await _apply_rerank(query, candidate_nodes, "node")
        nodes = _apply_importance_boost(candidate_nodes)[:top_k]
        duration = time.time() - start_time
        log_operation_success("search_nodes", duration, result_count=len(nodes))

        # 簡化節點資訊
        simplified_nodes = [_simplify_node(node) for node in nodes]

        # 非同步更新存取追蹤
        if app_config and app_config.enable_importance_tracking and nodes:
            node_uuids = [str(getattr(n, "uuid", "")) for n in nodes if getattr(n, "uuid", None)]
            if node_uuids:
                asyncio.create_task(update_access_metadata(graphiti.driver, node_uuids))

        return {
            "message": t("search.nodes_found", _srv_lang(), count=len(nodes)),
            "nodes": simplified_nodes,
            "query": query,
            "filters": {"group_ids": group_ids, "entity_types": entity_types},
            "duration": round(duration, 2),
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("search_nodes", e, query=query[:50], duration=duration)
        return create_error_response(e, "搜索節點失敗")


def _simplify_node(node: Any) -> dict:
    """
    簡化節點資訊，移除不必要的欄位。

    Args:
        node: 原始節點物件

    Returns:
        dict: 簡化後的節點資訊
    """
    # 過濾掉 embedding 相關欄位
    attrs = getattr(node, "attributes", {}) or {}
    attrs = {k: v for k, v in attrs.items() if "embedding" not in k.lower()}

    return {
        "name": getattr(node, "name", ""),
        "uuid": str(getattr(node, "uuid", "")),
        "created_at": format_timestamp(getattr(node, "created_at", "")),
        "summary": getattr(node, "summary", "")[:200],
        "group_id": getattr(node, "group_id", ""),
        "labels": getattr(node, "labels", []),
        "attributes": attrs,
    }


@mcp.tool()
async def search_memory_facts(
    query: str,
    max_facts: int = 10,
    group_ids: Optional[List[str]] = None,
    center_node_uuid: Optional[str] = None,
    edge_types: Optional[List[str]] = None,
    created_after: Optional[str] = None,
    created_before: Optional[str] = None,
    only_valid: bool = False,
    search_recipe: Optional[str] = None,
    valid_after: Optional[str] = None,
    valid_before: Optional[str] = None,
    reranker_min_score: Optional[float] = None,
    sim_min_score: Optional[float] = None,
    mmr_lambda: Optional[float] = None,
) -> dict:
    """
    搜索記憶事實（實體間的關係）。

    事實代表兩個實體之間的關係，例如「張三 -> 任職於 -> ABC 公司」。

    Args:
        query: 搜尋關鍵字
        max_facts: 返回事實的最大數量（上限 50）
        group_ids: 用於篩選的分組 ID 列表
        center_node_uuid: 可選的中心節點 UUID，以該節點為中心搜索相關事實
        edge_types: 關係類型過濾列表（例如 ["works_at", "knows"]）
        created_after: ISO datetime，只搜尋此時間之後建立的事實
        created_before: ISO datetime，只搜尋此時間之前建立的事實
        only_valid: 僅搜尋未失效（invalid_at 為空）的事實
        search_recipe: 邊搜尋策略（僅 edge_* 系列）；edge_node_distance 需配
            center_node_uuid。未指定時用 edge_rrf
        valid_after: ISO datetime，只搜尋生效時間於此之後的事實
        valid_before: ISO datetime，只搜尋生效時間於此之前的事實
        reranker_min_score: 重排分數下限（0-1）
        sim_min_score: 向量相似度下限（0-1）
        mmr_lambda: MMR 多樣性係數（0-1，僅 edge_mmr 生效）

    Returns:
        dict: 包含搜索結果的字典
            - facts: 符合條件的事實列表
            - query: 原始查詢
            - filters: 使用的篩選條件
            - duration: 搜索耗時
    """
    start_time = time.time()
    log_operation_start("search_facts", query=query[:50])

    try:
        # 驗證參數
        if max_facts <= 0:
            return create_error_response(
                ValueError("max_facts 必須為正整數"),
                "參數錯誤: max_facts 必須為正整數",
            )

        graphiti = await initialize_graphiti()

        # query 前處理：正規化（總是）+ 可選 LLM 展開
        query = _normalize_query(query)
        query = await _expand_query(query, graphiti)

        # recipe 選擇（僅允許 edge_* 系列）
        if search_recipe:
            if search_recipe not in _EDGE_SEARCH_RECIPES:
                return create_error_response(
                    ValueError(
                        f"search_memory_facts 僅支援 edge_* 策略: {sorted(_EDGE_SEARCH_RECIPES)}"
                    ),
                    "參數錯誤: 不支援的 search_recipe",
                )
            if search_recipe == "edge_node_distance" and not center_node_uuid:
                return create_error_response(
                    ValueError("edge_node_distance 需提供 center_node_uuid 作為距離基準點"),
                    "參數錯誤: edge_node_distance 缺少 center_node_uuid",
                )
            search_config = SEARCH_RECIPES[search_recipe].model_copy(deep=True)
        else:
            search_config = EDGE_HYBRID_SEARCH_RRF.model_copy(deep=True)

        # 建構過濾器
        search_filters = _build_search_filters(
            edge_types=edge_types,
            created_after=created_after,
            created_before=created_before,
            only_valid=only_valid,
            valid_after=valid_after,
            valid_before=valid_before,
        )

        # 放大候選池供 reranker 重排，回傳前再截斷至 max_facts
        top_k = min(max_facts, 50)
        search_config.limit = _candidate_pool_limit(top_k)
        _apply_search_tuning(search_config, reranker_min_score, sim_min_score, mmr_lambda)

        search_results = await graphiti.search_(
            query=query,
            config=search_config,
            group_ids=group_ids or [],
            center_node_uuid=center_node_uuid,
            search_filter=search_filters,
        )

        # 候選池先依重要性（access_count）加權微調，再截斷至 top_k
        edges = _apply_importance_boost(search_results.edges or [])[:top_k]
        duration = time.time() - start_time
        log_operation_success("search_facts", duration, result_count=len(edges))

        # 簡化邊資訊
        simplified_edges = [_simplify_edge(edge) for edge in edges]

        # 非同步更新存取追蹤
        if app_config and app_config.enable_importance_tracking and edges:
            edge_uuids = [str(getattr(e, "uuid", "")) for e in edges if getattr(e, "uuid", None)]
            if edge_uuids:
                asyncio.create_task(update_access_metadata(graphiti.driver, edge_uuids))

        return {
            "message": t("search.facts_found", _srv_lang(), count=len(edges)),
            "facts": simplified_edges,
            "query": query,
            "filters": {
                "group_ids": group_ids,
                "center_node_uuid": center_node_uuid,
                "edge_types": edge_types,
                "only_valid": only_valid,
                "search_recipe": search_recipe or "edge_rrf",
            },
            "duration": round(duration, 2),
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("search_facts", e, query=query[:50], duration=duration)
        return create_error_response(e, "搜索事實失敗")


def _simplify_edge(edge: Any) -> dict:
    """
    簡化邊（事實）資訊。

    Args:
        edge: 原始邊物件

    Returns:
        dict: 簡化後的邊資訊
    """
    invalid_at = getattr(edge, "invalid_at", None)
    return {
        "uuid": str(getattr(edge, "uuid", "")),
        "name": getattr(edge, "name", ""),
        "fact": getattr(edge, "fact", ""),
        "group_id": getattr(edge, "group_id", ""),
        "source_node_uuid": str(getattr(edge, "source_node_uuid", "")),
        "target_node_uuid": str(getattr(edge, "target_node_uuid", "")),
        "created_at": format_timestamp(getattr(edge, "created_at", "")),
        "valid_at": format_timestamp(getattr(edge, "valid_at", "")),
        "invalid_at": format_timestamp(invalid_at) if invalid_at else None,
        "episodes": getattr(edge, "episodes", []),
    }


# ============================================================================
# Phase 1: 暴露 graphiti-core 既有能力（F1-F4）
# ============================================================================


@mcp.tool()
async def add_episode_bulk(
    episodes: List[dict],
    group_id: Optional[str] = None,
    background: bool = True,
    excluded_entity_types: Optional[List[str]] = None,
) -> dict:
    """
    批量添加多條記憶到知識圖譜。

    每條記憶需包含 name 和 content 欄位。預設在背景處理（批次通常耗時）。

    Args:
        episodes: 記憶列表，每項為 dict 含 name（名稱）和 content（內容）
        group_id: 記憶分組 ID
        background: 是否背景處理（預設 True）
        excluded_entity_types: 排除的實體類型列表

    Returns:
        dict: 操作結果（背景模式返回 task_id）
    """
    if group_id is None:
        group_id = default_group_id

    if not episodes:
        return {"success": False, "error": t("bulk.empty_list", _srv_lang())}

    # 驗證每個 episode 的格式
    for i, ep in enumerate(episodes):
        if not isinstance(ep, dict) or "name" not in ep or "content" not in ep:
            return {
                "success": False,
                "error": t("bulk.invalid_format", _srv_lang(), index=i + 1),
            }

    # 轉換為 RawEpisode
    now = datetime.now(timezone.utc)
    raw_episodes = []
    for ep in episodes:
        raw_episodes.append(RawEpisode(
            name=ep["name"],
            content=ep["content"],
            source_description=ep.get("source_description", "MCP Server Bulk"),
            source=EpisodeType.text,
            reference_time=now,
        ))

    if background:
        task_id = str(uuid_mod.uuid4())[:8]
        task = MemoryTask(
            task_id=task_id,
            name=f"bulk_add_{len(episodes)}_episodes",
            group_id=group_id,
            status="pending",
            created_at=format_timestamp(now),
            chunks_total=len(episodes),
        )
        _memory_tasks[task_id] = task

        async def _bg_bulk(task_obj: MemoryTask) -> None:
            task_obj.status = "processing"
            try:
                graphiti = await initialize_graphiti()
                kwargs = {}
                if excluded_entity_types:
                    kwargs["excluded_entity_types"] = excluded_entity_types
                result = await graphiti.add_episode_bulk(
                    bulk_episodes=raw_episodes,
                    group_id=group_id,
                    **kwargs,
                )
                task_obj.status = "completed"
                task_obj.chunks_done = len(episodes)
                task_obj.result = {
                    "success": True,
                    "message": t("bulk.added", _srv_lang(), count=len(episodes)),
                    "count": len(episodes),
                }
            except Exception as e:
                task_obj.status = "failed"
                task_obj.error = str(e)[:500]
                logger.error(f"批量添加背景任務 {task_obj.task_id} 失敗: {e}")
            finally:
                task_obj.completed_at = datetime.now(timezone.utc).isoformat()
                await _memory_tasks.put(task_obj)

        asyncio.create_task(_bg_bulk(task))

        return {
            "success": True,
            "message": t("bulk.queued_background", _srv_lang(), count=len(episodes)),
            "task_id": task_id,
            "count": len(episodes),
            "method": "background",
            "note": t("task.note_query_status", _srv_lang()),
        }

    # 同步模式
    start_time = time.time()
    try:
        graphiti = await initialize_graphiti()
        kwargs = {}
        if excluded_entity_types:
            kwargs["excluded_entity_types"] = excluded_entity_types
        result = await graphiti.add_episode_bulk(
            bulk_episodes=raw_episodes,
            group_id=group_id,
            **kwargs,
        )
        duration = time.time() - start_time
        return {
            "success": True,
            "message": t("bulk.added", _srv_lang(), count=len(episodes)),
            "count": len(episodes),
            "processing_time": f"{duration:.2f}s",
            "method": "sync_bulk",
        }
    except Exception as e:
        duration = time.time() - start_time
        return create_error_response(e, t("bulk.failed", _srv_lang(), reason=str(e)[:200]))


@mcp.tool()
async def add_triplet(
    source_name: str,
    relation_name: str,
    target_name: str,
    fact: str,
    group_id: Optional[str] = None,
    source_labels: Optional[List[str]] = None,
    target_labels: Optional[List[str]] = None,
) -> dict:
    """
    直接添加結構化三元組到知識圖譜（跳過 LLM 實體提取，秒速完成）。

    例如：add_triplet("Alice", "works_at", "Google", "Alice works at Google")

    Args:
        source_name: 來源實體名稱
        relation_name: 關係名稱
        target_name: 目標實體名稱
        fact: 描述此關係的事實文字
        group_id: 記憶分組 ID
        source_labels: 來源實體的標籤列表（例如 ["Person"]）
        target_labels: 目標實體的標籤列表（例如 ["Organization"]）

    Returns:
        dict: 操作結果
    """
    if group_id is None:
        group_id = default_group_id

    start_time = time.time()
    log_operation_start("add_triplet", source=source_name, target=target_name)

    try:
        graphiti = await initialize_graphiti()

        now = datetime.now(timezone.utc)

        # 建構 EntityNode
        source_node = EntityNode(
            name=source_name,
            group_id=group_id,
            labels=source_labels or [],
            created_at=now,
        )

        target_node = EntityNode(
            name=target_name,
            group_id=group_id,
            labels=target_labels or [],
            created_at=now,
        )

        # 建構 EntityEdge
        edge = EntityEdge(
            name=relation_name,
            group_id=group_id,
            source_node_uuid=source_node.uuid,
            target_node_uuid=target_node.uuid,
            fact=fact,
            created_at=now,
            episodes=[],
        )

        # 調用 graphiti-core 的 add_triplet
        result = await graphiti.add_triplet(
            source_node=source_node,
            edge=edge,
            target_node=target_node,
        )

        duration = time.time() - start_time
        log_operation_success("add_triplet", duration)

        return {
            "success": True,
            "message": t("triplet.added", _srv_lang(), source=source_name, relation=relation_name, target=target_name),
            "source_node_uuid": source_node.uuid,
            "target_node_uuid": target_node.uuid,
            "edge_uuid": edge.uuid,
            "fact": fact,
            "group_id": group_id,
            "processing_time": f"{duration:.2f}s",
            "method": "direct_triplet",
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("add_triplet", e, duration=duration)
        return create_error_response(e, "添加三元組失敗")


@mcp.tool()
async def build_communities(
    group_ids: Optional[List[str]] = None,
    background: bool = True,
) -> dict:
    """
    觸發社群檢測與聚類分析。

    使用 Label Propagation 演算法對知識圖譜中的實體進行社群聚類，
    產生社群節點和摘要。預設在背景處理。

    Args:
        group_ids: 要分析的分組 ID 列表（空則分析全部）
        background: 是否背景處理（預設 True）

    Returns:
        dict: 操作結果（背景模式返回 task_id）
    """
    if background:
        task_id = str(uuid_mod.uuid4())[:8]
        task = MemoryTask(
            task_id=task_id,
            name="build_communities",
            group_id=",".join(group_ids) if group_ids else "all",
            status="pending",
            created_at=format_timestamp(datetime.now(timezone.utc)),
        )
        _memory_tasks[task_id] = task

        async def _bg_communities(task_obj: MemoryTask) -> None:
            task_obj.status = "processing"
            try:
                graphiti = await initialize_graphiti()
                community_nodes, community_edges = await graphiti.build_communities(
                    group_ids=group_ids,
                )
                task_obj.status = "completed"
                task_obj.result = {
                    "success": True,
                    "message": t("community.built", _srv_lang()),
                    "community_nodes": len(community_nodes),
                    "community_edges": len(community_edges),
                }
            except Exception as e:
                task_obj.status = "failed"
                task_obj.error = str(e)[:500]
                logger.error(f"社群建構背景任務 {task_obj.task_id} 失敗: {e}")
            finally:
                task_obj.completed_at = datetime.now(timezone.utc).isoformat()
                await _memory_tasks.put(task_obj)

        asyncio.create_task(_bg_communities(task))

        return {
            "success": True,
            "message": t("community.queued_background", _srv_lang()),
            "task_id": task_id,
            "method": "background",
            "note": t("task.note_query_status", _srv_lang()),
        }

    # 同步模式
    start_time = time.time()
    try:
        graphiti = await initialize_graphiti()
        community_nodes, community_edges = await graphiti.build_communities(
            group_ids=group_ids,
        )
        duration = time.time() - start_time

        simplified_communities = [_simplify_community_node(c) for c in community_nodes]

        return {
            "success": True,
            "message": t("community.built_detail", _srv_lang(), node_count=len(community_nodes), edge_count=len(community_edges)),
            "community_nodes": simplified_communities,
            "community_edges_count": len(community_edges),
            "processing_time": f"{duration:.2f}s",
        }
    except Exception as e:
        duration = time.time() - start_time
        return create_error_response(e, t("community.build_failed", _srv_lang()))


@mcp.tool()
async def advanced_search(
    query: str,
    search_recipe: str = "combined_rrf",
    max_results: int = 10,
    group_ids: Optional[List[str]] = None,
    center_node_uuid: Optional[str] = None,
    reranker_min_score: Optional[float] = None,
    sim_min_score: Optional[float] = None,
    mmr_lambda: Optional[float] = None,
) -> dict:
    """
    使用進階搜尋策略搜索知識圖譜。

    支援 16 種不同的搜尋策略（recipe），回傳完整的 SearchResults
    包含 nodes、edges、episodes、communities 四種結果。

    Args:
        query: 搜尋查詢
        search_recipe: 搜尋策略名稱，可選值：
            - combined_rrf / combined_mmr / combined_cross_encoder（綜合搜尋）
            - edge_rrf / edge_mmr / edge_node_distance / edge_episode_mentions / edge_cross_encoder（邊搜尋）
            - node_rrf / node_mmr / node_node_distance / node_episode_mentions / node_cross_encoder（節點搜尋）
            - community_rrf / community_mmr / community_cross_encoder（社群搜尋）
        max_results: 每類結果的最大數量（上限 50）
        group_ids: 分組 ID 列表
        center_node_uuid: 中心節點 UUID
        reranker_min_score: 重排分數下限（0-1）
        sim_min_score: 向量相似度下限（0-1）
        mmr_lambda: MMR 多樣性係數（0-1，僅 *_mmr recipe 生效）

    Returns:
        dict: 包含 nodes, edges, episodes, communities 的完整搜尋結果
    """
    start_time = time.time()
    log_operation_start("advanced_search", query=query[:50], recipe=search_recipe)

    try:
        graphiti = await initialize_graphiti()

        # query 前處理：正規化（總是）+ 可選 LLM 展開
        query = _normalize_query(query)
        query = await _expand_query(query, graphiti)

        # 取得搜尋配置
        if search_recipe not in SEARCH_RECIPES:
            return {
                "success": False,
                "error": t("search.unknown_recipe", _srv_lang(), recipe=search_recipe),
                "available_recipes": list(SEARCH_RECIPES.keys()),
            }

        search_config = SEARCH_RECIPES[search_recipe].model_copy(deep=True)
        top_k = min(max_results, 50)
        search_config.limit = _candidate_pool_limit(top_k)
        _apply_search_tuning(search_config, reranker_min_score, sim_min_score, mmr_lambda)

        # 執行搜索
        results = await graphiti.search_(
            query=query,
            config=search_config,
            group_ids=group_ids or [],
            center_node_uuid=center_node_uuid,
        )

        duration = time.time() - start_time
        simplified = _simplify_search_results(results)
        # 候選池放大後，回傳前截斷每類至 max_results
        for _cat in ("nodes", "edges", "episodes", "communities"):
            simplified[_cat] = simplified[_cat][:top_k]

        total = (
            len(simplified["nodes"])
            + len(simplified["edges"])
            + len(simplified["episodes"])
            + len(simplified["communities"])
        )
        log_operation_success("advanced_search", duration, result_count=total)

        return {
            "success": True,
            "message": t("search.advanced_done", _srv_lang(), recipe=search_recipe),
            "query": query,
            "recipe": search_recipe,
            "results": simplified,
            "counts": {
                "nodes": len(simplified["nodes"]),
                "edges": len(simplified["edges"]),
                "episodes": len(simplified["episodes"]),
                "communities": len(simplified["communities"]),
            },
            "duration": round(duration, 2),
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("advanced_search", e, query=query[:50], duration=duration)
        return create_error_response(e, "進階搜尋失敗")


@mcp.tool()
async def hybrid_search(
    query: str,
    max_results: int = 5,
    group_ids: Optional[List[str]] = None,
    project: Optional[str] = None,
) -> dict:
    """
    雙記憶混合搜尋：同時查詢 Graphiti 知識圖譜與 claude-mem 工作記憶並融合來源。

    - Graphiti：結構化實體節點 + 關係（跨 session 推理、向量 + 圖搜尋）
    - claude-mem：即時自動捕獲的 session 工作記憶（SQLite FTS + 向量）

    claude-mem 不可用時優雅降級為純 Graphiti 結果，不影響可用性。

    Args:
        query: 搜尋查詢
        max_results: 每個來源的結果上限
        group_ids: Graphiti 分組過濾
        project: claude-mem 專案過濾（可選）

    Returns:
        dict: graphiti_nodes（結構化）+ claude_mem（即時 text）+ sources
    """
    start_time = time.time()
    log_operation_start("hybrid_search", query=query[:50])
    try:
        # Graphiti 結構化搜尋（含本專案所有命中率改善：reranker / importance / query 展開）
        g_result = await search_memory_nodes(query, max_nodes=max_results, group_ids=group_ids)
        graphiti_nodes = g_result.get("nodes", []) if isinstance(g_result, dict) else []

        # claude-mem 即時工作記憶（優雅降級）
        cm_url = getattr(app_config, "claude_mem_url", "") if app_config else ""
        cm_text = await query_claude_mem(cm_url, query, project, max_results) if cm_url else None

        sources = ["graphiti"]
        if cm_text:
            sources.append("claude-mem")

        duration = time.time() - start_time
        log_operation_success("hybrid_search", duration, result_count=len(graphiti_nodes))
        return {
            "success": True,
            "query": query,
            "graphiti_nodes": graphiti_nodes,
            "claude_mem": cm_text or "(claude-mem 不可用或無結果，已降級為純 Graphiti)",
            "sources": sources,
            "duration": round(duration, 2),
        }
    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("hybrid_search", e, query=query[:50], duration=duration)
        return create_error_response(e, "雙記憶混合搜尋失敗")


@mcp.tool()
async def get_episodes(last_n: int = 10, group_id: str = "") -> dict:
    """
    獲取最近的記憶片段。

    Args:
        last_n: 獲取最近記憶片段的數量（上限 50）
        group_id: 用於篩選的分組 ID

    Returns:
        dict: 包含記憶片段列表的字典
            - episodes: 記憶片段列表
            - duration: 查詢耗時
    """
    start_time = time.time()
    log_operation_start("get_episodes", last_n=last_n)

    try:
        graphiti = await initialize_graphiti()

        # 獲取記憶片段
        episodes = await graphiti.retrieve_episodes(
            reference_time=datetime.now(timezone.utc),
            group_ids=[group_id] if group_id else None,
            last_n=min(last_n, 50),
        )

        duration = time.time() - start_time
        log_operation_success("get_episodes", duration, result_count=len(episodes))

        # 簡化記憶片段資訊
        simplified_episodes = [
            {
                "name": getattr(ep, "name", ""),
                "content": getattr(ep, "content", "")[:500],
                "uuid": str(getattr(ep, "uuid", "")),
                "group_id": getattr(ep, "group_id", ""),
                "created_at": format_timestamp(getattr(ep, "created_at", "")),
            }
            for ep in episodes
        ]

        return {
            "message": t("episodes.found", _srv_lang(), count=len(episodes)),
            "episodes": simplified_episodes,
            "duration": round(duration, 2),
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("get_episodes", e, last_n=last_n, duration=duration)
        return create_error_response(e, "獲取記憶片段失敗")


# ============================================================================
# Phase 2: 記憶品質增強（F6, F8）
# ============================================================================


@mcp.tool()
async def check_conflicts(
    source_name: str,
    target_name: str,
    group_id: Optional[str] = None,
) -> dict:
    """
    偵測兩個實體之間的事實衝突。

    搜尋兩實體之間的所有邊，區分有效事實和已失效事實，
    幫助識別知識圖譜中的矛盾資訊。

    Args:
        source_name: 來源實體名稱
        target_name: 目標實體名稱
        group_id: 分組 ID

    Returns:
        dict: 包含 active_facts, invalidated_facts, has_conflicts
    """
    if group_id is None:
        group_id = default_group_id

    start_time = time.time()
    log_operation_start("check_conflicts", source=source_name, target=target_name)

    try:
        graphiti = await initialize_graphiti()

        # 先搜尋兩個實體的節點 UUID
        source_results = await graphiti.search_(
            query=source_name,
            config=NODE_HYBRID_SEARCH_RRF.model_copy(deep=True),
            group_ids=[group_id] if group_id else [],
        )
        target_results = await graphiti.search_(
            query=target_name,
            config=NODE_HYBRID_SEARCH_RRF.model_copy(deep=True),
            group_ids=[group_id] if group_id else [],
        )

        source_nodes = source_results.nodes or []
        target_nodes = target_results.nodes or []

        if not source_nodes:
            return {"success": False, "error": t("entity.not_found", _srv_lang(), name=source_name)}
        if not target_nodes:
            return {"success": False, "error": t("entity.not_found", _srv_lang(), name=target_name)}

        source_uuid = str(source_nodes[0].uuid)
        target_uuid = str(target_nodes[0].uuid)

        # 取得兩節點間的所有邊
        edges = await EntityEdge.get_between_nodes(
            graphiti.driver, source_uuid, target_uuid,
        )

        active_facts = []
        invalidated_facts = []

        for edge in edges:
            edge_info = _simplify_edge(edge)
            if getattr(edge, "invalid_at", None):
                invalidated_facts.append(edge_info)
            else:
                active_facts.append(edge_info)

        has_conflicts = len(invalidated_facts) > 0 and len(active_facts) > 0

        duration = time.time() - start_time
        log_operation_success("check_conflicts", duration)

        return {
            "success": True,
            "source_name": source_name,
            "source_uuid": source_uuid,
            "target_name": target_name,
            "target_uuid": target_uuid,
            "active_facts": active_facts,
            "invalidated_facts": invalidated_facts,
            "has_conflicts": has_conflicts,
            "total_edges": len(edges),
            "message": t(
                "conflict.summary_conflict" if has_conflicts else "conflict.summary",
                _srv_lang(),
                active=len(active_facts),
                invalidated=len(invalidated_facts),
            ),
            "duration": round(duration, 2),
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("check_conflicts", e, duration=duration)
        return create_error_response(e, "衝突偵測失敗")


@mcp.tool()
async def get_node_edges(
    node_uuid: str,
    include_inbound: bool = True,
    include_outbound: bool = True,
    max_edges: int = 50,
) -> dict:
    """
    探索節點的所有入邊和出邊關係。

    Args:
        node_uuid: 節點 UUID
        include_inbound: 是否包含入邊（指向此節點的關係）
        include_outbound: 是否包含出邊（從此節點出發的關係）
        max_edges: 每個方向的最大邊數（上限 100）

    Returns:
        dict: 包含 inbound_edges 和 outbound_edges 的字典
    """
    start_time = time.time()
    log_operation_start("get_node_edges", uuid=node_uuid)

    try:
        graphiti = await initialize_graphiti()
        limit = min(max_edges, 100)

        inbound_edges = []
        outbound_edges = []

        async with graphiti.driver.session() as session:
            if include_outbound:
                result = await session.run(
                    """
                    MATCH (s:Entity {uuid: $uuid})-[r:RELATES_TO]->(t:Entity)
                    RETURN r.uuid AS uuid, r.name AS name, r.fact AS fact,
                           r.group_id AS group_id,
                           s.name AS source_name, t.name AS target_name,
                           t.uuid AS target_uuid,
                           r.created_at AS created_at,
                           r.invalid_at AS invalid_at
                    LIMIT $limit
                    """,
                    {"uuid": node_uuid, "limit": limit},
                )
                async for record in result:
                    outbound_edges.append({
                        "uuid": record["uuid"],
                        "name": record["name"],
                        "fact": record["fact"],
                        "group_id": record["group_id"],
                        "source_name": record["source_name"],
                        "target_name": record["target_name"],
                        "target_uuid": record["target_uuid"],
                        "created_at": format_timestamp(record["created_at"]),
                        "invalid_at": format_timestamp(record["invalid_at"]) if record["invalid_at"] else None,
                    })

            if include_inbound:
                result = await session.run(
                    """
                    MATCH (s:Entity)-[r:RELATES_TO]->(t:Entity {uuid: $uuid})
                    RETURN r.uuid AS uuid, r.name AS name, r.fact AS fact,
                           r.group_id AS group_id,
                           s.name AS source_name, t.name AS target_name,
                           s.uuid AS source_uuid,
                           r.created_at AS created_at,
                           r.invalid_at AS invalid_at
                    LIMIT $limit
                    """,
                    {"uuid": node_uuid, "limit": limit},
                )
                async for record in result:
                    inbound_edges.append({
                        "uuid": record["uuid"],
                        "name": record["name"],
                        "fact": record["fact"],
                        "group_id": record["group_id"],
                        "source_name": record["source_name"],
                        "target_name": record["target_name"],
                        "source_uuid": record["source_uuid"],
                        "created_at": format_timestamp(record["created_at"]),
                        "invalid_at": format_timestamp(record["invalid_at"]) if record["invalid_at"] else None,
                    })

        duration = time.time() - start_time
        log_operation_success("get_node_edges", duration)

        return {
            "success": True,
            "node_uuid": node_uuid,
            "inbound_edges": inbound_edges,
            "outbound_edges": outbound_edges,
            "total_inbound": len(inbound_edges),
            "total_outbound": len(outbound_edges),
            "message": t("node_edges.found", _srv_lang(), inbound=len(inbound_edges), outbound=len(outbound_edges)),
            "duration": round(duration, 2),
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("get_node_edges", e, uuid=node_uuid, duration=duration)
        return create_error_response(e, f"探索節點關係失敗: {node_uuid}")


@mcp.tool()
async def test_connection() -> dict:
    """
    測試各組件的連接狀態。

    測試項目：
    - Neo4j 資料庫連接
    - Ollama LLM 服務
    - 嵌入器服務

    Returns:
        dict: 包含各組件狀態的字典
    """
    try:
        start_time = time.time()

        graphiti = await initialize_graphiti()

        # 並行測試 LLM 和嵌入器
        llm_status, embedder_status = await asyncio.gather(
            _test_llm(graphiti),
            _test_embedder(graphiti),
        )

        duration = time.time() - start_time

        return {
            "message": t("connection.test_done", _srv_lang()),
            "neo4j": "OK",
            "ollama_llm": llm_status,
            "embedder": embedder_status,
            "duration": round(duration, 2),
        }

    except Exception as e:
        return create_error_response(e, "連接測試失敗")


async def _test_llm(graphiti: Graphiti) -> str:
    """測試 LLM 連接。"""
    try:
        from graphiti_core.prompts.models import Message
        test_response = await graphiti.llm_client.generate_response(
            [Message(role="user", content="請回答：1+1=?")]
        )
        return "OK" if test_response else "回應為空"
    except Exception as e:
        return f"錯誤: {str(e)[:100]}"


async def _test_embedder(graphiti: Graphiti) -> str:
    """測試嵌入器連接。"""
    try:
        test_embedding = await graphiti.embedder.create("測試")
        return "正常" if test_embedding and len(test_embedding) > 0 else "嵌入生成失敗"
    except Exception as e:
        return f"錯誤: {str(e)[:100]}"


# ============================================================================
# Phase 3: 進階智慧（F9-F10）
# ============================================================================


@mcp.tool()
async def get_stale_memories(
    days_threshold: int = 30,
    min_access_count: int = 2,
    group_id: Optional[str] = None,
    limit: int = 50,
) -> dict:
    """
    查詢過時記憶（長時間未存取且存取次數低的節點和邊）。

    需要先啟用重要性追蹤（ENABLE_IMPORTANCE_TRACKING=true）才有存取資料。

    Args:
        days_threshold: 超過此天數未存取的視為過時（預設 30）
        min_access_count: 存取次數低於此值的才列入（預設 2）
        group_id: 可選的分組 ID 篩選
        limit: 回傳上限（預設 50）

    Returns:
        dict: 包含 stale_nodes 和 stale_edges 的過時記憶列表
    """
    start_time = time.time()
    log_operation_start("get_stale_memories", days=days_threshold)

    try:
        graphiti = await initialize_graphiti()

        # 使用配置覆蓋預設值
        if app_config:
            if days_threshold == 30:
                days_threshold = app_config.stale_days_threshold
            if min_access_count == 2:
                min_access_count = app_config.stale_min_access_count

        result = await get_stale_entities(
            driver=graphiti.driver,
            days_threshold=days_threshold,
            min_access_count=min_access_count,
            group_id=group_id or "",
            limit=min(limit, 200),
        )

        duration = time.time() - start_time
        log_operation_success("get_stale_memories", duration, total=result.get("total", 0))

        return {
            "success": True,
            "message": t("stale.found", _srv_lang(), total=result['total']),
            "stale_nodes": result["stale_nodes"],
            "stale_edges": result["stale_edges"],
            "total": result["total"],
            "criteria": {
                "days_threshold": days_threshold,
                "min_access_count": min_access_count,
                "group_id": group_id,
            },
            "duration": round(duration, 2),
            "note": t("stale.note_cleanup", _srv_lang()),
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("get_stale_memories", e, duration=duration)
        return create_error_response(e, "查詢過時記憶失敗")


@mcp.tool()
async def cleanup_stale_memories(
    days_threshold: int = 30,
    min_access_count: int = 2,
    group_id: Optional[str] = None,
    limit: int = 50,
    dry_run: bool = True,
) -> dict:
    """
    清理過時記憶。預設為預覽模式（dry_run=True），不會實際刪除。

    Args:
        days_threshold: 超過此天數未存取的視為過時（預設 30）
        min_access_count: 存取次數低於此值的才清理（預設 2）
        group_id: 可選的分組 ID 篩選
        limit: 清理上限（預設 50）
        dry_run: True 時僅預覽不刪除，False 時實際刪除

    Returns:
        dict: 清理結果（預覽模式列出將被刪除的項目）
    """
    start_time = time.time()
    log_operation_start("cleanup_stale_memories", dry_run=dry_run)

    try:
        graphiti = await initialize_graphiti()

        if app_config:
            if days_threshold == 30:
                days_threshold = app_config.stale_days_threshold
            if min_access_count == 2:
                min_access_count = app_config.stale_min_access_count

        result = await cleanup_stale_entities(
            driver=graphiti.driver,
            days_threshold=days_threshold,
            min_access_count=min_access_count,
            group_id=group_id or "",
            limit=min(limit, 200),
            dry_run=dry_run,
        )

        duration = time.time() - start_time
        log_operation_success("cleanup_stale_memories", duration, mode=result.get("mode"))

        return {
            "success": True,
            **result,
            "criteria": {
                "days_threshold": days_threshold,
                "min_access_count": min_access_count,
                "group_id": group_id,
            },
            "duration": round(duration, 2),
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("cleanup_stale_memories", e, duration=duration)
        return create_error_response(e, "清理過時記憶失敗")


@mcp.tool()
async def clear_graph(group_ids: Optional[List[str]] = None) -> dict:
    """
    清除圖資料庫。

    Args:
        group_ids: 要清除的分組 ID 列表。若為 None 則清除所有資料。

    Returns:
        dict: 操作結果

    Warning:
        此操作不可逆，請謹慎使用。
    """
    try:
        start_time = time.time()
        graphiti = await initialize_graphiti()

        if group_ids:
            await clear_data(graphiti.driver, group_ids=group_ids)
            message = t("graph.cleared_groups", _srv_lang(), groups=', '.join(group_ids))
        else:
            await graphiti.clear()
            message = t("graph.cleared_all", _srv_lang())

        # 重置快取的實例
        global graphiti_instance
        graphiti_instance = None

        duration = time.time() - start_time

        return {"message": message, "duration": round(duration, 2)}

    except Exception as e:
        return create_error_response(e, t("graph.clear_failed", _srv_lang()))


@mcp.tool()
async def delete_entity_edge(uuid: str) -> dict:
    """
    刪除圖中的實體邊（關係）。

    Args:
        uuid: 要刪除的實體邊 UUID

    Returns:
        dict: 操作結果
    """
    start_time = time.time()
    log_operation_start("delete_entity_edge", uuid=uuid)

    try:
        graphiti = await initialize_graphiti()

        entity_edge = await EntityEdge.get_by_uuid(graphiti.driver, uuid)
        await entity_edge.delete(graphiti.driver)

        duration = time.time() - start_time
        log_operation_success("delete_entity_edge", duration, uuid=uuid)

        return {
            "success": True,
            "message": t("edge.deleted", _srv_lang(), uuid=uuid),
            "duration": round(duration, 2),
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("delete_entity_edge", e, uuid=uuid, duration=duration)
        return create_error_response(e, t("edge.delete_failed", _srv_lang(), uuid=uuid))


@mcp.tool()
async def delete_episode(uuid: str) -> dict:
    """
    刪除記憶片段。

    Args:
        uuid: 要刪除的記憶片段 UUID

    Returns:
        dict: 操作結果
    """
    start_time = time.time()
    log_operation_start("delete_episode", uuid=uuid)

    try:
        graphiti = await initialize_graphiti()

        episodic_node = await EpisodicNode.get_by_uuid(graphiti.driver, uuid)
        await episodic_node.delete(graphiti.driver)

        duration = time.time() - start_time
        log_operation_success("delete_episode", duration, uuid=uuid)

        return {
            "success": True,
            "message": t("episode.deleted_simple", _srv_lang(), uuid=uuid),
            "duration": round(duration, 2),
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("delete_episode", e, uuid=uuid, duration=duration)
        return create_error_response(e, f"刪除記憶片段失敗: {uuid}")


@mcp.tool()
async def get_entity_edge(uuid: str) -> dict:
    """
    獲取特定實體邊的詳細資訊。

    Args:
        uuid: 實體邊的 UUID

    Returns:
        dict: 包含實體邊詳細資訊的字典
    """
    start_time = time.time()
    log_operation_start("get_entity_edge", uuid=uuid)

    try:
        graphiti = await initialize_graphiti()

        entity_edge = await EntityEdge.get_by_uuid(graphiti.driver, uuid)

        duration = time.time() - start_time
        log_operation_success("get_entity_edge", duration, uuid=uuid)

        invalid_at = getattr(entity_edge, "invalid_at", None)

        return {
            "success": True,
            "edge": {
                "uuid": str(entity_edge.uuid),
                "source_node_uuid": str(entity_edge.source_node_uuid),
                "target_node_uuid": str(entity_edge.target_node_uuid),
                "fact": getattr(entity_edge, "fact", ""),
                "name": getattr(entity_edge, "name", ""),
                "group_id": getattr(entity_edge, "group_id", ""),
                "created_at": format_timestamp(getattr(entity_edge, "created_at", "")),
                "valid_at": format_timestamp(getattr(entity_edge, "valid_at", "")),
                "invalid_at": format_timestamp(invalid_at) if invalid_at else None,
                "episodes": getattr(entity_edge, "episodes", []),
            },
            "duration": round(duration, 2),
        }

    except Exception as e:
        duration = time.time() - start_time
        log_operation_error("get_entity_edge", e, uuid=uuid, duration=duration)
        return create_error_response(e, f"獲取實體邊失敗: {uuid}")


@mcp.tool()
async def get_status() -> dict:
    """
    獲取服務狀態和資料庫連接狀況。

    Returns:
        dict: 包含各組件狀態的詳細資訊
    """
    try:
        start_time = time.time()

        status_info = {
            "service": _service_name,
            "status": "checking",
            "components": {},
        }

        # 並行測試所有組件
        db_status, llm_status, emb_status = await asyncio.gather(
            _check_database_status(),
            _check_llm_status(),
            _check_embedder_status(),
        )
        status_info["components"]["database"] = db_status
        status_info["components"]["llm"] = llm_status
        status_info["components"]["embedder"] = emb_status

        # 判斷整體狀態
        all_connected = all(
            comp.get("status") in ["connected", "not_configured"]
            for comp in status_info["components"].values()
        )
        status_info["status"] = "healthy" if all_connected else "degraded"
        status_info["duration"] = round(time.time() - start_time, 2)

        return status_info

    except Exception as e:
        return {
            "service": _service_name,
            "status": "error",
            "error": str(e),
            "message": t("status.check_failed", _srv_lang()),
        }


async def _check_database_status() -> dict:
    """檢查資料庫連接狀態。"""
    try:
        graphiti = await initialize_graphiti()

        async with graphiti.driver.session() as session:
            result = await session.run("MATCH (n) RETURN count(n) as count")
            records = [record async for record in result]
            node_count = records[0]["count"] if records else 0

        return {"status": "connected", "type": "Neo4j", "node_count": node_count}
    except Exception as e:
        return {"status": "error", "error": str(e)[:100]}


async def _check_llm_status() -> dict:
    """檢查 LLM 連接狀態。"""
    try:
        graphiti = await initialize_graphiti()

        if graphiti.llm_client:
            from graphiti_core.prompts.models import Message
            test_response = await graphiti.llm_client.generate_response(
                [Message(role="user", content="回答: 1")]
            )
            # 根據 provider 取得對應模型名稱
            model_name = app_config.get_active_model()
            return {
                "status": "connected" if test_response else "no_response",
                "provider": app_config.llm_provider,
                "model": model_name,
            }
        return {"status": "not_configured"}
    except Exception as e:
        return {"status": "error", "error": str(e)[:100]}


async def _check_embedder_status() -> dict:
    """檢查嵌入器連接狀態。"""
    try:
        graphiti = await initialize_graphiti()

        test_embedding = await graphiti.embedder.create("test")
        # 根據 embedding provider 取得對應 embedder 資訊
        if app_config.get_embedding_provider() == "glm":
            emb_model = app_config.glm.embedding_model
            emb_dim = app_config.glm.embedding_dimensions
        else:
            emb_model = app_config.embedder.model
            emb_dim = app_config.embedder.dimensions
        return {
            "status": "connected" if test_embedding else "no_response",
            "model": emb_model,
            "dimensions": emb_dim,
        }
    except Exception as e:
        return {"status": "error", "error": str(e)[:100]}


# ============================================================================
# 伺服器配置與啟動
# ============================================================================


def configure_uvicorn_logging() -> None:
    """配置 uvicorn 日誌格式。"""
    LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

    for logger_name in ["uvicorn", "uvicorn.error", "uvicorn.access"]:
        uvicorn_logger = logging.getLogger(logger_name)
        uvicorn_logger.handlers.clear()
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT))
        uvicorn_logger.addHandler(handler)
        uvicorn_logger.propagate = False


# 嘗試添加健康檢查端點與 Web 管理介面
try:
    from starlette.responses import JSONResponse

    @mcp.custom_route("/health", methods=["GET"])
    async def health_check(request) -> JSONResponse:
        """輕量 liveness 檢查 — 僅確認程序存活。"""
        return JSONResponse(
            {"status": "healthy", "service": "graphiti-ollama-mcp", "version": "1.0.0"}
        )

    @mcp.custom_route("/health/ready", methods=["GET"])
    async def health_ready(request) -> JSONResponse:
        """深度 readiness 檢查 — 實際檢查 Neo4j 連線狀態。"""
        try:
            graphiti = await initialize_graphiti()
            async with graphiti.driver.session() as session:
                result = await session.run("RETURN 1 AS ok")
                _ = [r async for r in result]
            return JSONResponse(
                {"status": "ready", "neo4j": "connected", "service": "graphiti-ollama-mcp"}
            )
        except Exception as e:
            return JSONResponse(
                {"status": "not_ready", "error": str(e)[:200], "service": "graphiti-ollama-mcp"},
                status_code=503,
            )

    # 注入 Web 管理介面路由（含 CORS 配置）
    from src.web_api import create_web_routes

    _web_routes = create_web_routes(
        get_graphiti_fn=initialize_graphiti,
        cors_origins=app_config.server.cors_origins if app_config else ["*"],
        add_memory_fn=add_memory_simple,   # 共用完整寫入流程（去重、切分、background、fallback）
    )
    mcp._custom_starlette_routes.extend(_web_routes)

except ImportError:
    pass  # Starlette 不可用時跳過健康檢查端點與 Web 介面


def main() -> None:
    """
    主程序入口點。

    解析命令列參數並啟動 MCP 伺服器。

    支援的傳輸模式：
        - stdio: 標準輸入輸出（預設）
        - sse: Server-Sent Events
        - http: HTTP streamable（推薦）
    """
    global app_config, logger

    parser = argparse.ArgumentParser(description="Graphiti Ollama MCP Server")
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "sse", "http"],
        help="傳輸模式: stdio, sse, http",
    )
    parser.add_argument("--config", help="配置檔案路徑")
    parser.add_argument("--host", default="0.0.0.0", help="服務器主機地址")
    parser.add_argument("--port", type=int, default=8000, help="服務器端口")
    parser.add_argument("--group-id", help="圖形命名空間 ID")

    args = parser.parse_args()

    try:
        # 載入配置
        app_config = load_config(args.config)

        # 覆蓋命令列指定的參數
        if args.host != "0.0.0.0":
            app_config.server.host = args.host
        if args.port != 8000:
            app_config.server.port = args.port

        # 設定顯示時區
        configure_timezone(app_config.display_timezone)

        # 設置日誌
        graphiti_logger = setup_logging(app_config.logging)
        logger = graphiti_logger.get_logger("graphiti_mcp")
        log_system_info()

        # 記錄配置摘要
        config_dict = {
            "ollama_model": app_config.ollama.model,
            "neo4j_uri": app_config.neo4j.uri,
            "embedder_model": app_config.embedder.model,
            "log_level": app_config.logging.level,
            "transport": args.transport,
        }
        log_config_summary(config_dict)

        main_logger = logging.getLogger("main")
        main_logger.info("Graphiti + Ollama MCP 服務器初始化完成")

        # 設置 MCP 伺服器
        mcp.settings.host = app_config.server.host
        mcp.settings.port = app_config.server.port
        mcp.settings.stateless_http = True

        # 根據傳輸方式啟動
        _run_server(args.transport, main_logger)

    except KeyboardInterrupt:
        main_logger = logging.getLogger("main")
        main_logger.info("正在關閉服務器...")
        if graphiti_instance:
            try:
                asyncio.run(graphiti_instance.driver.close())
                main_logger.info("Neo4j 連線已關閉")
            except Exception:
                pass
        main_logger.info("服務器已停止")
        sys.exit(0)
    except Exception as e:
        logging.getLogger("main").error(f"服務器啟動失敗: {e}")
        import traceback

        traceback.print_exc()
        sys.exit(1)


async def _startup_warmup() -> None:
    """
    啟動時預熱連線：驗證 Neo4j 和 Ollama 是否可達。

    此函數不會阻塞啟動流程。連線失敗時僅記錄 WARNING，
    允許服務先起來，等外部服務恢復後自動重連。
    """
    warmup_logger = logging.getLogger("startup")
    warmup_logger.info("開始啟動連線預熱...")

    # 初始化任務持久化儲存
    try:
        await initialize_task_store()
        warmup_logger.info("✓ 任務持久化儲存初始化成功")
    except Exception as e:
        warmup_logger.warning(f"⚠ 任務儲存初始化失敗（將使用純記憶體模式）: {e}")

    try:
        graphiti = await initialize_graphiti()
        warmup_logger.info("✓ Graphiti 實例初始化成功")

        # 驗證 Neo4j 連線
        try:
            async with graphiti.driver.session() as session:
                result = await session.run("RETURN 1 AS ok")
                _ = [r async for r in result]
            warmup_logger.info("✓ Neo4j 連線成功")
        except Exception as e:
            warmup_logger.warning(f"⚠ Neo4j 連線失敗: {e}（將在首次工具呼叫時重試）")

        # 驗證 LLM
        provider = app_config.llm_provider
        if graphiti.llm_client:
            model_name = app_config.get_active_model()
            warmup_logger.info(f"✓ {provider.upper()} LLM 就緒（模型: {model_name}）")
        else:
            warmup_logger.warning(f"⚠ {provider.upper()} LLM 客戶端未初始化")

        # 驗證嵌入器
        emb_provider = app_config.get_embedding_provider()
        if emb_provider == "glm":
            warmup_logger.info(f"✓ 嵌入器就緒（模型: {app_config.glm.embedding_model}，提供者: GLM）")
        else:
            warmup_logger.info(f"✓ 嵌入器就緒（模型: {app_config.embedder.model}，提供者: Ollama）")

    except Exception as e:
        warmup_logger.warning(f"⚠ 啟動預熱失敗: {e}（將在首次工具呼叫時重試）")


async def _run_http_with_warmup() -> None:
    """HTTP 模式啟動：先觸發預熱，再啟動 HTTP 伺服器。"""
    # 非同步預熱（不阻塞）
    asyncio.create_task(_startup_warmup())
    await mcp.run_streamable_http_async()


def _run_server(transport: str, main_logger: logging.Logger) -> None:
    """
    根據指定的傳輸模式啟動伺服器。

    Args:
        transport: 傳輸模式
        main_logger: 日誌記錄器
    """
    if transport == "stdio":
        main_logger.info("使用 stdio 傳輸模式")
        asyncio.run(mcp.run_stdio_async())

    elif transport == "sse":
        main_logger.info("使用 SSE 傳輸模式")
        main_logger.info(
            f"服務器地址: http://{app_config.server.host}:{app_config.server.port}/sse"
        )
        asyncio.run(mcp.run_sse_async())

    elif transport == "http":
        display_host = (
            "localhost" if app_config.server.host == "0.0.0.0" else app_config.server.host
        )

        main_logger.info("=" * 60)
        main_logger.info("使用 HTTP Streamable 傳輸模式（推薦）")
        main_logger.info(f"基礎 URL: http://{display_host}:{app_config.server.port}/")
        main_logger.info(f"MCP 端點: http://{display_host}:{app_config.server.port}/mcp/")
        main_logger.info(f"健康檢查: http://{display_host}:{app_config.server.port}/health")
        main_logger.info(f"Web 管理: http://{display_host}:{app_config.server.port}/")
        main_logger.info("=" * 60)

        configure_uvicorn_logging()
        asyncio.run(_run_http_with_warmup())


if __name__ == "__main__":
    main()
