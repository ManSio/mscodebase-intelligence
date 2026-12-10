"""Юнит/интеграционные тесты LiveSyncServer (WS-протокол live-sync).

Используем фейковый registry/factory — без поднятия LanceDB/embedder.
Проверяем (§0.0 желания пользователя: out-of-the-box, без self-index):
- hello авто-регистрирует проект (roots-only, без fallback на самого себя);
- change кладёт живой контент в LiveBuffer (по абс. пути, кросс-IDE);
- save сбрасывает оверлей + триггерит дебаунс-переиндексацию файла;
- auth: Bearer-токен из MSCODEBASE_REMOTE_TOKEN (как у HTTP-гейта).
"""

import asyncio
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from src.core.di_container import IndexerFactoryKey
from src.core.indexing.project_indexer_registry import ProjectIndexerRegistry
from src.sync.live_buffer import get_live_buffer
from src.sync.server import LiveSyncServer


class _FakeIndexer:
    def __init__(self):
        self.calls = []  # записи (_index_single_file, rel, content, source)
        self.bm25_batch = None
        self.searcher = None

    def _index_single_file(self, full_path, rel_str, content=None, source="filesystem"):
        self.calls.append((str(full_path), rel_str, content, source))


class _FakeRegistry:
    def __init__(self):
        self.registered = []
        self._state = "READY"

    def get_indexer(self, project_path, factory=None):
        self.registered.append(Path(project_path).resolve())
        return _FakeIndexer()

    def get_state(self, project_path):
        return self._state


class _FakeServices:
    def __init__(self, registry, factory):
        self._registry = registry
        self._factory = factory

    def resolve(self, key):
        if key is ProjectIndexerRegistry:
            return self._registry
        if key is IndexerFactoryKey:
            return self._factory
        raise KeyError(key)


@pytest.fixture
def server_and_registry(tmp_path):
    get_live_buffer().__class__ and get_live_buffer()  # no-op
    registry = _FakeRegistry()
    factory = lambda p: _FakeIndexer()  # noqa: E731
    services = _FakeServices(registry, factory)
    srv = LiveSyncServer(services, token="")
    return srv, registry


def test_hello_auto_registers_project(server_and_registry, tmp_path):
    srv, registry = server_and_registry
    root = tmp_path / "proj"
    root.mkdir()
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": str(root), "repo_id": "x"})
            resp = ws.receive_json()
    assert resp["type"] == "registered"
    assert resp["state"] == "READY"
    # Проект авто-зарегистрирован (без ручного пути).
    assert root.resolve() in registry.registered


def test_change_stores_live_buffer(server_and_registry, tmp_path):
    srv, _ = server_and_registry
    root = tmp_path / "proj"
    root.mkdir()
    f = root / "a.py"
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": str(root)})
            ws.receive_json()
            ws.send_json(
                {
                    "type": "change",
                    "root": str(root),
                    "abs_path": str(f),
                    "content": "print(1)",
                    "version": 3,
                }
            )
            ws.receive_json()  # ack
    # Живой контент доступен из оверлея по абс. пути.
    assert get_live_buffer().get(str(f)) == "print(1)"


def test_stale_version_dropped_from_buffer(server_and_registry, tmp_path):
    srv, _ = server_and_registry
    root = tmp_path / "proj"
    root.mkdir()
    f = root / "a.py"
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": str(root)})
            ws.receive_json()
            ws.send_json(
                {"type": "change", "root": str(root), "abs_path": str(f),
                 "content": "v2", "version": 2}
            )
            ws.receive_json()
            # Внеочередная старая версия — сервер отбрасывает (без ack или с ack false?).
            ws.send_json(
                {"type": "change", "root": str(root), "abs_path": str(f),
                 "content": "STALE", "version": 1}
            )
            # Может прийти ack только если применено; проверим буфер напрямую.
    assert get_live_buffer().get(str(f)) == "v2"


def test_save_drops_buffer_and_reindexes(server_and_registry, tmp_path):
    srv, registry = server_and_registry
    root = tmp_path / "proj"
    root.mkdir()
    f = root / "a.py"
    (root / "a.py").write_text("disk content", encoding="utf-8")
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": str(root)})
            ws.receive_json()
            ws.send_json(
                {"type": "change", "root": str(root), "abs_path": str(f),
                 "content": "unsaved", "version": 1}
            )
            ws.receive_json()
            ws.send_json(
                {"type": "save", "root": str(root), "abs_path": str(f)}
            )
            # даём фону сработать
            time_sleep()
    # Оверлей сброшен (диск теперь авторитет).
    assert get_live_buffer().get(str(f)) is None


def test_hello_rejects_non_abs_root(server_and_registry, tmp_path):
    srv, _ = server_and_registry
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": "relative/path"})
            resp = ws.receive_json()
    assert resp["type"] == "error"


def test_auth_requires_bearer(tmp_path):
    registry = _FakeRegistry()
    factory = lambda p: _FakeIndexer()  # noqa: E731
    services = _FakeServices(registry, factory)
    srv = LiveSyncServer(services, token="SECRET")
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        # Без токена — сервер закрывает (disconnect до accept).
        with pytest.raises(Exception):
            with c.websocket_connect("/ws/sync") as ws:
                ws.send_json({"type": "hello", "root": str(tmp_path)})


def test_auth_ok_with_token(tmp_path):
    registry = _FakeRegistry()
    factory = lambda p: _FakeIndexer()  # noqa: E731
    services = _FakeServices(registry, factory)
    srv = LiveSyncServer(services, token="SECRET")
    app = _build_ws_app(srv)
    root = tmp_path / "proj"
    root.mkdir()
    with TestClient(app) as c:
        with c.websocket_connect(
            "/ws/sync", headers={"Authorization": "Bearer SECRET"}
        ) as ws:
            ws.send_json({"type": "hello", "root": str(root)})
            resp = ws.receive_json()
    assert resp["type"] == "registered"


def _build_ws_app(srv):
    from starlette.applications import Starlette
    from starlette.routing import WebSocketRoute

    return Starlette(routes=[WebSocketRoute("/ws/sync", srv.handle_websocket)])


def time_sleep():
    # Даём фоновому asyncio-таску (reindex) шанс отработать.
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            loop.run_until_complete(asyncio.sleep(0.2))
        else:
            asyncio.run(asyncio.sleep(0.05))
    except Exception:  # noqa: BLE001 - тест-таймер, проглатываем намеренно
        pass


# ── ADR-0010: клиент не выбирает файл вне зарегистрированного корня ──


def test_change_outside_registered_root_rejected(server_and_registry, tmp_path):
    """F-5: abs_path вне корня не попадает в оверлей (иначе агент читает чужой текст)."""
    srv, _ = server_and_registry
    root = tmp_path / "proj"
    root.mkdir()
    outside = tmp_path / "secret.py"
    outside.write_text("original", encoding="utf-8")
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": str(root)})
            ws.receive_json()
            ws.send_json(
                {
                    "type": "change",
                    "abs_path": str(outside),
                    "content": "ATTACKER TEXT",
                    "version": 1,
                }
            )
            resp = ws.receive_json()
    assert resp["type"] == "error"
    assert "outside registered root" in resp["message"]
    assert get_live_buffer().get(str(outside)) is None


def test_hello_switches_root(server_and_registry, tmp_path):
    """Смена workspace folder: второй hello с другим корнем переключает сессию.

    Штатный клиент VS Code делает это при смене папки; запрет ломал live-sync
    молча (ревью 2026-12-09). Containment сохраняется — против нового корня.
    """
    srv, _ = server_and_registry
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    fa = root_a / "f.py"
    fb = root_b / "g.py"
    fa.write_text("x", encoding="utf-8")
    fb.write_text("y", encoding="utf-8")
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": str(root_a)})
            ws.receive_json()
            ws.send_json({"type": "hello", "root": str(root_b)})
            assert ws.receive_json()["type"] == "registered"
            # файл старого корня больше не «внутри»
            ws.send_json(
                {"type": "change", "abs_path": str(fa), "content": "A", "version": 1}
            )
            assert ws.receive_json()["type"] == "error"
            # файл нового корня — внутри
            ws.send_json(
                {"type": "change", "abs_path": str(fb), "content": "B", "version": 1}
            )
            assert ws.receive_json()["type"] == "ack"
    assert get_live_buffer().get(str(fa)) is None
    assert get_live_buffer().get(str(fb)) == "B"


def test_hello_rejects_system_or_home_root(server_and_registry):
    """Containment самореферентен, если клиент выбирает корень диска или домашний каталог."""
    srv, _ = server_and_registry
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": str(Path.home())})
            resp = ws.receive_json()
    assert resp["type"] == "error"
    assert "refusing system/drive/home root" in resp["message"]


def test_hello_dirty_outside_root_ignored(server_and_registry, tmp_path):
    """Ре-синхронизация dirty в hello не кладёт в оверлей файл вне корня."""
    srv, _ = server_and_registry
    root = tmp_path / "proj"
    root.mkdir()
    outside = tmp_path / "secret.py"
    outside.write_text("original", encoding="utf-8")
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json(
                {
                    "type": "hello",
                    "root": str(root),
                    "dirty": [
                        {"abs_path": str(outside), "content": "ATTACK", "version": 1}
                    ],
                }
            )
            ws.receive_json()
    assert get_live_buffer().get(str(outside)) is None


def test_save_outside_root_rejected(server_and_registry, tmp_path):
    """save не переиндексирует файл вне корня соединения."""
    srv, _ = server_and_registry
    root = tmp_path / "proj"
    root.mkdir()
    outside = tmp_path / "secret.py"
    outside.write_text("x", encoding="utf-8")
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": str(root)})
            ws.receive_json()
            ws.send_json({"type": "save", "abs_path": str(outside)})
            # `hello` всегда отвечает: второй ответ гарантирует, что receive
            # не заблокируется, если guard внезапно выключен (мутация).
            ws.send_json({"type": "hello", "root": str(root)})
            resp = ws.receive_json()
    assert resp["type"] == "error"
    assert "save: abs_path outside registered root" in resp["message"]


def test_save_ignores_root_from_message(server_and_registry, tmp_path):
    """save не берёт root из сообщения: переиндексация идёт по корню из hello."""
    srv, registry = server_and_registry
    root = tmp_path / "proj"
    root.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    f = root / "a.py"
    f.write_text("disk", encoding="utf-8")
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": str(root)})
            ws.receive_json()
            ws.send_json(
                {"type": "save", "root": str(other), "abs_path": str(f)}
            )
            time_sleep()
    assert registry.registered, "reindex did not run"
    assert registry.registered[-1] == root.resolve()


def test_close_from_other_root_keeps_buffer(server_and_registry, tmp_path):
    """close с чужого корня не сбрасывает оверлей проекта."""
    srv, _ = server_and_registry
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    f = root_a / "f.py"
    f.write_text("x", encoding="utf-8")
    app = _build_ws_app(srv)
    with TestClient(app) as c:
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": str(root_a)})
            ws.receive_json()
            ws.send_json(
                {"type": "change", "abs_path": str(f), "content": "live", "version": 1}
            )
            ws.receive_json()
        with c.websocket_connect("/ws/sync") as ws:
            ws.send_json({"type": "hello", "root": str(root_b)})
            ws.receive_json()
            ws.send_json({"type": "close", "abs_path": str(f)})
    assert get_live_buffer().get(str(f)) == "live"
