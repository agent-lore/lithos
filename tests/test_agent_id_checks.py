"""Agent id checks (task 75167417): every path that brings in an agent id
refuses a malformed id, a case variant of a registered id and, while
``coordination.require_registered_agents`` is on, an unregistered id on a
write, with an error that names the id to use."""

import logging

import aiosqlite
import pytest

from lithos.agent_registry import (
    AGENT_ID_CASE_SQL,
    AGENT_SIMILAR_IDS_SQL,
    SYSTEM_AGENTS,
    is_valid_agent_id,
    suggest_agent_id,
)
from lithos.config import LithosConfig
from lithos.coordination import CoordinationService
from lithos.errors import AgentIdError
from lithos.server import LithosServer
from tests.helpers import call_tool


@pytest.fixture
def strict(test_config: LithosConfig) -> LithosConfig:
    """The shared test config turns the check off; these tests turn it on."""
    test_config.coordination.require_registered_agents = True
    return test_config


async def _insert_legacy_row(service: CoordinationService, agent_id: str) -> None:
    """A row from before the id rule existed, written straight to the table."""
    async with aiosqlite.connect(service.db_path) as db:
        await db.execute("INSERT INTO agents (id) VALUES (?)", (agent_id,))
        await db.commit()


class TestIdRule:
    @pytest.mark.parametrize(
        "agent_id", ["garuda", "claude-code-dns", "a", "agent-0", "x" * 64, "a--b"]
    )
    def test_valid(self, agent_id: str) -> None:
        assert is_valid_agent_id(agent_id)

    @pytest.mark.parametrize(
        "agent_id",
        ["", "Garuda", "claude-opus-4.8", "-x", "x-", "has space", "x" * 65, "über", "a_b"],
    )
    def test_invalid(self, agent_id: str) -> None:
        assert not is_valid_agent_id(agent_id)

    @pytest.mark.parametrize(
        ("raw", "suggestion"),
        [
            ("Garuda", "garuda"),
            (
                "claude-opus-4.8 (Dave live gate, Romulus 2026-07-12)",
                "claude-opus-4-8-dave-live-gate-romulus-2026-07-12",
            ),
            ("lithos_edge_upsert", "lithos-edge-upsert"),
            ("!!!", "agent"),
        ],
    )
    def test_suggestion(self, raw: str, suggestion: str) -> None:
        assert suggest_agent_id(raw) == suggestion
        assert is_valid_agent_id(suggest_agent_id(raw))


class TestWrites:
    """``ensure_agent_known`` runs on every write."""

    async def test_registered_id_proceeds(self, strict, coordination_service) -> None:
        await coordination_service.register_agent("claude-code-dns", name="Claude Code (dns)")

        await coordination_service.ensure_agent_known("claude-code-dns")

        assert await coordination_service.get_agent("claude-code-dns") is not None

    async def test_archived_id_proceeds_and_is_restored(self, strict, coordination_service) -> None:
        await coordination_service.register_agent("garuda")
        await coordination_service.archive_agent("garuda")

        await coordination_service.ensure_agent_known("garuda")

        agent = await coordination_service.get_agent("garuda")
        assert agent is not None and agent.archived_at is None

    async def test_unregistered_id_is_refused_naming_similar_ids(
        self, strict, coordination_service
    ) -> None:
        for agent_id in ("claude-code-dns", "claude-code-samsara", "claude", "codex-gpt5"):
            await coordination_service.register_agent(agent_id)
        await coordination_service.register_agent("claude-old")
        await coordination_service.archive_agent("claude-old")

        with pytest.raises(AgentIdError) as exc_info:
            await coordination_service.ensure_agent_known("claude-code-new-session")

        err = exc_info.value
        assert err.code == "agent_not_registered"
        assert sorted(err.extra["similar_ids"]) == [
            "claude",
            "claude-code-dns",
            "claude-code-samsara",
        ]
        assert "lithos_agent_register(id='claude-code-new-session'" in err.message
        assert await coordination_service.get_agent("claude-code-new-session") is None

    async def test_unregistered_id_with_nothing_similar(self, strict, coordination_service):
        with pytest.raises(AgentIdError) as exc_info:
            await coordination_service.ensure_agent_known("researcher")

        assert exc_info.value.code == "agent_not_registered"
        assert exc_info.value.extra == {"similar_ids": []}

    async def test_case_variant_is_refused_naming_the_registered_id(
        self, strict, coordination_service
    ) -> None:
        await coordination_service.register_agent("garuda", name="Garuda")

        with pytest.raises(AgentIdError) as exc_info:
            await coordination_service.ensure_agent_known("Garuda")

        err = exc_info.value
        assert err.code == "agent_id_case_mismatch"
        assert err.extra == {"existing_id": "garuda"}
        assert "use 'garuda'" in err.message
        assert await coordination_service.get_agent("Garuda") is None

    async def test_malformed_id_is_refused_with_a_suggestion(
        self, strict, coordination_service
    ) -> None:
        with pytest.raises(AgentIdError) as exc_info:
            await coordination_service.ensure_agent_known("claude-opus-4.8")

        err = exc_info.value
        assert err.code == "invalid_agent_id"
        assert err.extra == {"suggested_id": "claude-opus-4-8"}

    async def test_malformed_id_whose_suggestion_is_registered_names_it(
        self, strict, coordination_service
    ) -> None:
        await coordination_service.register_agent("hema-events-scout")

        with pytest.raises(AgentIdError) as exc_info:
            await coordination_service.ensure_agent_known("hema_events_scout")

        assert exc_info.value.code == "invalid_agent_id"
        assert exc_info.value.extra == {"existing_id": "hema-events-scout"}

    async def test_setting_off_creates_a_well_formed_new_id(
        self, test_config, coordination_service
    ) -> None:
        assert test_config.coordination.require_registered_agents is False

        await coordination_service.ensure_agent_known("researcher")

        assert await coordination_service.get_agent("researcher") is not None

    async def test_setting_off_still_refuses_malformed_and_case_variants(
        self, test_config, coordination_service
    ) -> None:
        await coordination_service.register_agent("garuda")

        for agent_id, code in (("Garuda", "agent_id_case_mismatch"), ("a b", "invalid_agent_id")):
            with pytest.raises(AgentIdError) as exc_info:
                await coordination_service.ensure_agent_known(agent_id)
            assert exc_info.value.code == code

    async def test_a_legacy_malformed_row_still_writes(self, strict, coordination_service):
        """Rows from before the rule stay usable: refusing them would orphan
        their history. Archiving retires them."""
        await _insert_legacy_row(coordination_service, "Garuda")

        await coordination_service.ensure_agent_known("Garuda")


class TestRegister:
    async def test_new_valid_id_is_created(self, strict, coordination_service) -> None:
        assert await coordination_service.register_agent("garuda") == (True, True)

    async def test_existing_id_is_updated(self, strict, coordination_service) -> None:
        await coordination_service.register_agent("garuda")

        assert await coordination_service.register_agent("garuda", name="Garuda") == (
            True,
            False,
        )

    async def test_case_variant_is_refused(self, strict, coordination_service) -> None:
        await coordination_service.register_agent("garuda")

        with pytest.raises(AgentIdError) as exc_info:
            await coordination_service.register_agent("Garuda", name="Garuda")

        assert exc_info.value.code == "agent_id_case_mismatch"
        assert exc_info.value.extra == {"existing_id": "garuda"}

    async def test_malformed_id_is_refused(self, strict, coordination_service) -> None:
        with pytest.raises(AgentIdError) as exc_info:
            await coordination_service.register_agent("Claude Code (dns)")

        assert exc_info.value.code == "invalid_agent_id"
        assert exc_info.value.extra == {"suggested_id": "claude-code-dns"}

    async def test_a_legacy_malformed_row_does_not_block_its_valid_spelling(
        self, strict, coordination_service
    ) -> None:
        """``Garuda`` from before the rule is no id to point anyone at."""
        await _insert_legacy_row(coordination_service, "Garuda")

        assert await coordination_service.register_agent("garuda") == (True, True)


class TestSystemAgents:
    async def test_registered_at_startup(self, strict, coordination_service) -> None:
        for agent_id in SYSTEM_AGENTS:
            await coordination_service.ensure_agent_known(agent_id)
            agent = await coordination_service.get_agent(agent_id)
            assert agent is not None and agent.type == "lithos-internal"

    async def test_startup_leaves_an_existing_row_alone(self, strict, coordination_service) -> None:
        await coordination_service.archive_agent("lithos-enrich")

        await coordination_service.initialize()

        agent = await coordination_service.get_agent("lithos-enrich")
        assert agent is not None and agent.archived_at is not None


class TestQueryPlans:
    """The sub-linear rule: both lookups SEARCH an index, never SCAN."""

    async def _plan(self, service: CoordinationService, sql: str, params: tuple) -> list[str]:
        async with aiosqlite.connect(service.db_path) as db:
            cursor = await db.execute(f"EXPLAIN QUERY PLAN {sql}", params)
            return [row[3] for row in await cursor.fetchall()]

    async def test_case_variant_lookup(self, coordination_service) -> None:
        plan = await self._plan(coordination_service, AGENT_ID_CASE_SQL, ("Garuda", "Garuda"))
        assert plan and all("SCAN" not in detail for detail in plan), plan
        assert any("idx_agents_id_lower" in detail for detail in plan), plan

    async def test_similar_ids_lookup(self, coordination_service) -> None:
        plan = await self._plan(
            coordination_service, AGENT_SIMILAR_IDS_SQL, ("claude", "claude-", "claude.", 5)
        )
        assert plan and all("SCAN agents" not in detail for detail in plan), plan


@pytest.mark.integration
class TestToolResponses:
    """The error reaches the agent as an envelope naming the id to use."""

    async def test_write_with_a_case_variant(self, strict, server: LithosServer) -> None:
        await call_tool(server, "lithos_agent_register", {"id": "garuda", "name": "Garuda"})

        result = await call_tool(
            server,
            "lithos_write",
            {"title": "Daily plan", "content": "Plan.", "agent": "Garuda"},
        )

        assert result["status"] == "error"
        assert result["code"] == "agent_id_case_mismatch"
        assert result["existing_id"] == "garuda"
        assert server.knowledge.document_count == 0

    async def test_a_refusal_is_logged_on_the_server(
        self, strict, server: LithosServer, caplog
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="lithos.tools"):
            await call_tool(
                server, "lithos_write", {"title": "Plan", "content": "Plan.", "agent": "newcomer"}
            )

        assert "lithos_write refused agent id 'newcomer': agent_not_registered" in [
            r.getMessage() for r in caplog.records
        ]

    async def test_register_a_case_variant(self, strict, server: LithosServer) -> None:
        await call_tool(server, "lithos_agent_register", {"id": "garuda"})

        result = await call_tool(server, "lithos_agent_register", {"id": "Garuda"})

        assert result == {
            "status": "error",
            "code": "agent_id_case_mismatch",
            "message": "Agent id 'Garuda' is not registered, but 'garuda' is. "
            "Agent ids are lowercase: use 'garuda'.",
            "existing_id": "garuda",
        }

    async def test_task_create_by_an_unregistered_id(self, strict, server: LithosServer):
        result = await call_tool(
            server, "lithos_task_create", {"title": "Do a thing", "agent": "researcher"}
        )

        assert result["status"] == "error"
        assert result["code"] == "agent_not_registered"
        assert result["similar_ids"] == []

    async def test_registering_then_writing_succeeds(self, strict, server: LithosServer):
        await call_tool(
            server,
            "lithos_agent_register",
            {"id": "researcher", "name": "Researcher", "type": "test"},
        )

        result = await call_tool(
            server, "lithos_task_create", {"title": "Do a thing", "agent": "researcher"}
        )

        assert "task_id" in result

    async def _contradiction(self, server: LithosServer) -> tuple[str, str, str]:
        """Two notes by a registered author and a ``contradicts`` edge between them."""
        await call_tool(server, "lithos_agent_register", {"id": "author", "name": "Author"})
        alpha = await call_tool(
            server, "lithos_write", {"title": "Alpha", "content": "X is true.", "agent": "author"}
        )
        beta = await call_tool(
            server, "lithos_write", {"title": "Beta", "content": "X is false.", "agent": "author"}
        )
        edge = await call_tool(
            server,
            "lithos_edge_upsert",
            {
                "from_id": alpha["id"],
                "to_id": beta["id"],
                "type": "contradicts",
                "weight": 1.0,
                "namespace": "default",
                "provenance_actor": "author",
            },
        )
        return alpha["id"], beta["id"], edge["edge_id"]

    @pytest.mark.parametrize("resolution", ["accepted_dual", "superseded", "refuted", "merged"])
    async def test_refused_resolver_leaves_the_conflict_unchanged(
        self, strict, server: LithosServer, resolution: str
    ) -> None:
        alpha_id, beta_id, edge_id = await self._contradiction(server)
        before = await call_tool(server, "lithos_edge_list", {"from_id": alpha_id})

        result = await call_tool(
            server,
            "lithos_conflict_resolve",
            {
                "edge_id": edge_id,
                "resolution": resolution,
                "resolver": "reviewer",
                "winner_id": alpha_id,
            },
        )

        assert result["status"] == "error"
        assert result["code"] == "agent_not_registered"
        after = await call_tool(server, "lithos_edge_list", {"from_id": alpha_id})
        assert after == before
        (edge,) = [e for e in after["results"] if e["edge_id"] == edge_id]
        assert edge["conflict_state"] is None
        assert edge["provenance_actor"] == "author"
        winner, _ = await server.knowledge.read(id=alpha_id)
        assert winner.metadata.supersedes is None
        assert beta_id

    async def test_registered_resolver_resolves(self, strict, server: LithosServer) -> None:
        alpha_id, beta_id, edge_id = await self._contradiction(server)
        await call_tool(server, "lithos_agent_register", {"id": "reviewer", "name": "Reviewer"})

        result = await call_tool(
            server,
            "lithos_conflict_resolve",
            {
                "edge_id": edge_id,
                "resolution": "superseded",
                "resolver": "reviewer",
                "winner_id": alpha_id,
            },
        )

        assert result["status"] == "ok"
        winner, _ = await server.knowledge.read(id=alpha_id)
        assert winner.metadata.supersedes == beta_id

    async def test_edge_upsert_with_an_empty_actor_is_refused(
        self, strict, server: LithosServer
    ) -> None:
        result = await call_tool(
            server,
            "lithos_edge_upsert",
            {
                "from_id": "note-a",
                "to_id": "note-b",
                "type": "related_to",
                "weight": 0.5,
                "namespace": "default",
                "provenance_actor": "",
            },
        )

        assert result["status"] == "error"
        assert result["code"] == "invalid_agent_id"
        listed = await call_tool(server, "lithos_edge_list", {"from_id": "note-a"})
        assert listed["results"] == []
