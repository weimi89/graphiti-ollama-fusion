"""
LocalBGEReranker 記憶體控管與 cross-encoder 單例測試。

服務長期不重啟，重排模型必須「用時載入、用後釋放暫存、閒置卸載」，
且 Graphiti 本體與 post-rerank 只能共用一份模型。以假模型驗證行為，不載入真實權重。
"""

import asyncio
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.cross_encoder_client import LocalBGEReranker, PassthroughCrossEncoder  # noqa: E402


class _FakeModel:
    def __init__(self):
        self.calls = 0

    def predict(self, pairs):
        self.calls += 1
        # 以 passage 長度當分數，方便驗證排序
        return [float(len(p[1])) for p in pairs]


def _make(monkeypatch, idle=0, fail_predict=False):
    rr = LocalBGEReranker(max_length=512, fp16=True, idle_unload_sec=idle)
    stats = {"loads": 0, "releases": 0}

    def fake_load():
        stats["loads"] += 1
        model = _FakeModel()
        if fail_predict:
            def boom(_pairs):
                raise RuntimeError("推論失敗")
            model.predict = boom
        rr._model = model
        rr._device = "mps"

    def fake_release():
        stats["releases"] += 1

    monkeypatch.setattr(rr, "_load_locked", fake_load)
    monkeypatch.setattr(rr, "_release_cache", fake_release)
    return rr, stats


class TestLocalBGEReranker:
    def test_not_loaded_until_first_rank(self, monkeypatch):
        rr, stats = _make(monkeypatch)
        assert not rr.loaded and stats["loads"] == 0
        out = asyncio.run(rr.rank("q", ["aa", "a", "aaa"]))
        assert [p for p, _ in out] == ["aaa", "aa", "a"]
        assert rr.loaded and stats["loads"] == 1

    def test_reuses_model_and_releases_cache_every_call(self, monkeypatch):
        rr, stats = _make(monkeypatch)
        asyncio.run(rr.rank("q", ["a", "b"]))
        asyncio.run(rr.rank("q", ["a", "b"]))
        assert stats["loads"] == 1
        assert stats["releases"] == 2

    def test_empty_passages_does_not_load(self, monkeypatch):
        rr, stats = _make(monkeypatch)
        assert asyncio.run(rr.rank("q", [])) == []
        assert stats["loads"] == 0

    def test_idle_unload_frees_model(self, monkeypatch):
        rr, stats = _make(monkeypatch, idle=1)
        asyncio.run(rr.rank("q", ["a", "b"]))
        assert rr.loaded
        time.sleep(1.5)
        assert not rr.loaded
        # 卸載後再次使用會重新載入
        asyncio.run(rr.rank("q", ["a", "b"]))
        assert rr.loaded and stats["loads"] == 2

    def test_recent_use_postpones_unload(self, monkeypatch):
        rr, _ = _make(monkeypatch, idle=1)
        asyncio.run(rr.rank("q", ["a", "b"]))
        time.sleep(0.6)
        asyncio.run(rr.rank("q", ["a", "b"]))
        time.sleep(0.6)
        assert rr.loaded  # 第二次使用重置了閒置計時
        time.sleep(0.8)
        assert not rr.loaded

    def test_idle_zero_keeps_resident(self, monkeypatch):
        rr, _ = _make(monkeypatch, idle=0)
        asyncio.run(rr.rank("q", ["a", "b"]))
        assert rr._timer is None and rr.loaded

    def test_predict_failure_keeps_order_and_releases(self, monkeypatch):
        rr, stats = _make(monkeypatch, fail_predict=True)
        out = asyncio.run(rr.rank("q", ["x", "y", "z"]))
        assert [p for p, _ in out] == ["x", "y", "z"]
        assert stats["releases"] == 1

    def test_load_failure_backs_off_without_retry(self, monkeypatch):
        rr = LocalBGEReranker(idle_unload_sec=0)
        attempts = {"n": 0}

        def boom():
            attempts["n"] += 1
            raise OSError("權重下載失敗")

        monkeypatch.setattr(rr, "_load_locked", boom)
        monkeypatch.setattr(rr, "_release_cache", lambda: None)
        out = asyncio.run(rr.rank("q", ["x", "y"]))
        assert [p for p, _ in out] == ["x", "y"]
        assert not rr.available
        asyncio.run(rr.rank("q", ["x", "y"]))
        assert attempts["n"] == 1  # 冷卻期內不重試載入

    def test_load_retries_after_backoff(self, monkeypatch):
        rr, stats = _make(monkeypatch)
        rr._load_failed_at = time.time() - rr.LOAD_RETRY_BACKOFF_SEC - 1
        assert rr.available
        asyncio.run(rr.rank("q", ["a", "b"]))
        assert stats["loads"] == 1 and rr._load_failed_at is None

    def test_manual_unload(self, monkeypatch):
        rr, _ = _make(monkeypatch)
        asyncio.run(rr.rank("q", ["a", "b"]))
        rr.unload()
        assert not rr.loaded


class TestSharedCrossEncoder:
    """Graphiti 本體與 post-rerank 必須共用同一個實例，避免模型載入兩份。"""

    @pytest.fixture(autouse=True)
    def _reset(self, monkeypatch):
        import graphiti_mcp_server as server
        from src.config import GraphitiConfig
        monkeypatch.setattr(server, "app_config", GraphitiConfig())
        monkeypatch.setattr(server, "_cross_encoder_cache", {"client": None, "provider": None})
        yield

    def test_same_instance_for_graphiti_and_search(self, monkeypatch):
        import graphiti_mcp_server as server
        created = []

        def fake_create():
            obj = LocalBGEReranker(idle_unload_sec=0)
            created.append(obj)
            return obj

        monkeypatch.setattr(server.app_config.cross_encoder, "provider", "bge")
        monkeypatch.setattr(server, "_create_cross_encoder", fake_create)
        a = server._get_cross_encoder()
        b = server._get_search_reranker()
        assert a is b and len(created) == 1

    def test_provider_change_rebuilds(self, monkeypatch):
        import graphiti_mcp_server as server
        monkeypatch.setattr(server, "_create_cross_encoder", lambda: object())
        monkeypatch.setattr(server.app_config.cross_encoder, "provider", "bge")
        first = server._get_cross_encoder()
        monkeypatch.setattr(server.app_config.cross_encoder, "provider", "llm")
        assert server._get_cross_encoder() is not first

    def test_passthrough_means_no_search_rerank(self, monkeypatch):
        import graphiti_mcp_server as server
        monkeypatch.setattr(server.app_config.cross_encoder, "provider", "bge")
        monkeypatch.setattr(server, "_create_cross_encoder", lambda: PassthroughCrossEncoder())
        assert server._get_search_reranker() is None

    def test_failed_local_model_disables_search_rerank(self, monkeypatch):
        import graphiti_mcp_server as server
        rr = LocalBGEReranker(idle_unload_sec=0)
        rr._load_failed_at = time.time()
        monkeypatch.setattr(server.app_config.cross_encoder, "provider", "bge")
        monkeypatch.setattr(server, "_create_cross_encoder", lambda: rr)
        assert server._get_search_reranker() is None

    def test_provider_none_means_no_search_rerank(self, monkeypatch):
        import graphiti_mcp_server as server
        monkeypatch.setattr(server.app_config.cross_encoder, "provider", "none")
        assert server._get_search_reranker() is None


class TestBgeMemoryConfig:
    def test_defaults(self):
        from src.config import CrossEncoderConfig
        c = CrossEncoderConfig()
        assert (c.bge_max_length, c.bge_fp16, c.bge_idle_unload_sec) == (512, True, 600)

    def test_validation(self):
        from src.config import CrossEncoderConfig
        assert CrossEncoderConfig(bge_max_length=0).get_errors()
        assert CrossEncoderConfig(bge_idle_unload_sec=-1).get_errors()
        assert not CrossEncoderConfig(bge_idle_unload_sec=0).get_errors()

    def test_env_override(self, monkeypatch):
        from src.config import GraphitiConfig, _load_graphiti_settings
        monkeypatch.setenv("CROSS_ENCODER_BGE_MAX_LENGTH", "256")
        monkeypatch.setenv("CROSS_ENCODER_BGE_FP16", "false")
        monkeypatch.setenv("CROSS_ENCODER_BGE_IDLE_UNLOAD_SEC", "0")
        cfg = GraphitiConfig()
        _load_graphiti_settings(cfg)
        assert cfg.cross_encoder.bge_max_length == 256
        assert cfg.cross_encoder.bge_fp16 is False
        assert cfg.cross_encoder.bge_idle_unload_sec == 0
