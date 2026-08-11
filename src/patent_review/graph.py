import asyncio
from pathlib import Path
from typing import Callable, TypedDict

import langsmith as ls
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph

from .db import migrate


class TechnicalState(TypedDict):
    case_id: str
    task_id: str
    attempt_id: str
    artifact_path: str
    waiting_input_type: str
    node_position: str


TECHNICAL_FIELDS = set(TechnicalState.__annotations__)


def _validate_state(state: TechnicalState, thread_id: str) -> None:
    if set(state) != TECHNICAL_FIELDS:
        raise ValueError("checkpoint state must contain only technical fields")
    if any(not isinstance(value, str) for value in state.values()):
        raise ValueError("checkpoint fields must be strings")
    if not thread_id or state["case_id"] != thread_id:
        raise ValueError("checkpoint thread_id must match case_id")


def _build_graph(checkpointer: AsyncSqliteSaver):
    builder = StateGraph(TechnicalState)
    builder.add_node("wait", lambda state: {"node_position": "waiting"})
    builder.add_node(
        "finish",
        lambda state: {"node_position": "complete", "waiting_input_type": ""},
    )
    builder.add_edge(START, "wait")
    builder.add_edge("wait", "finish")
    builder.add_edge("finish", END)
    return builder.compile(checkpointer=checkpointer, interrupt_before=["finish"])


def _build_m2_graph(
    checkpointer: AsyncSqliteSaver,
    coordinator: Callable[[TechnicalState], TechnicalState],
    target_fetch: Callable[[TechnicalState], TechnicalState],
    task_info: Callable[[TechnicalState], TechnicalState],
    feature: Callable[[TechnicalState], TechnicalState],
):
    async def call(
        callback: Callable[[TechnicalState], TechnicalState], state: TechnicalState
    ) -> TechnicalState:
        result = await asyncio.to_thread(callback, state)
        _validate_state(result, state["case_id"])
        return result

    async def coordinator_node(state: TechnicalState) -> TechnicalState:
        return await call(coordinator, state)

    async def target_fetch_node(state: TechnicalState) -> TechnicalState:
        return await call(target_fetch, state)

    async def task_info_node(state: TechnicalState) -> TechnicalState:
        return await call(task_info, state)

    async def feature_node(state: TechnicalState) -> TechnicalState:
        return await call(feature, state)

    builder = StateGraph(TechnicalState)
    builder.add_node("coordinator", coordinator_node)
    builder.add_node("target_fetch", target_fetch_node)
    builder.add_node("task_info", task_info_node)
    builder.add_node("feature", feature_node)
    builder.add_edge(START, "coordinator")
    builder.add_conditional_edges(
        "coordinator",
        lambda state: state["node_position"],
        {
            "target_fetch": "target_fetch",
            "task_info": "task_info",
            "feature": "feature",
            "complete": END,
            "waiting": END,
            "blocked": END,
        },
    )
    for node in ("target_fetch", "task_info", "feature"):
        builder.add_edge(node, "coordinator")
    return builder.compile(checkpointer=checkpointer)


async def run_checkpoint(
    database: Path,
    thread_id: str,
    state: TechnicalState | None,
) -> TechnicalState:
    if state is not None:
        _validate_state(state, thread_id)
    elif not thread_id:
        raise ValueError("thread_id is required")
    await asyncio.to_thread(migrate, database)
    config = {"configurable": {"thread_id": thread_id}}
    with ls.tracing_context(enabled=False):
        async with AsyncSqliteSaver.from_conn_string(str(database)) as checkpointer:
            for pragma in (
                "PRAGMA journal_mode=WAL",
                "PRAGMA synchronous=FULL",
                "PRAGMA foreign_keys=ON",
                "PRAGMA busy_timeout=30000",
            ):
                cursor = await checkpointer.conn.execute(pragma)
                await cursor.close()
            await checkpointer.setup()
            return await _build_graph(checkpointer).ainvoke(state, config)


async def run_m2_graph(
    database: Path,
    thread_id: str,
    state: TechnicalState,
    *,
    coordinator: Callable[[TechnicalState], TechnicalState],
    target_fetch: Callable[[TechnicalState], TechnicalState],
    task_info: Callable[[TechnicalState], TechnicalState],
    feature: Callable[[TechnicalState], TechnicalState],
    resume: bool,
) -> TechnicalState:
    _validate_state(state, thread_id)
    await asyncio.to_thread(migrate, database)
    config = {"configurable": {"thread_id": thread_id}}
    with ls.tracing_context(enabled=False):
        async with AsyncSqliteSaver.from_conn_string(str(database)) as checkpointer:
            for pragma in (
                "PRAGMA journal_mode=WAL",
                "PRAGMA synchronous=FULL",
                "PRAGMA foreign_keys=ON",
                "PRAGMA busy_timeout=30000",
            ):
                cursor = await checkpointer.conn.execute(pragma)
                await cursor.close()
            await checkpointer.setup()
            graph = _build_m2_graph(
                checkpointer, coordinator, target_fetch, task_info, feature
            )
            checkpoint = await graph.aget_state(config)
            graph_input = None if resume and checkpoint.next else state
            result = await graph.ainvoke(graph_input, config)
    _validate_state(result, thread_id)
    return result


async def read_checkpoint_state(
    database: Path,
    thread_id: str,
) -> TechnicalState | None:
    """Read only the persisted technical channels for one workflow thread."""
    if not thread_id:
        raise ValueError("thread_id is required")
    await asyncio.to_thread(migrate, database)
    config = {"configurable": {"thread_id": thread_id}}
    with ls.tracing_context(enabled=False):
        async with AsyncSqliteSaver.from_conn_string(str(database)) as checkpointer:
            for pragma in (
                "PRAGMA journal_mode=WAL",
                "PRAGMA synchronous=FULL",
                "PRAGMA foreign_keys=ON",
                "PRAGMA busy_timeout=30000",
            ):
                cursor = await checkpointer.conn.execute(pragma)
                await cursor.close()
            await checkpointer.setup()
            checkpoint = await checkpointer.aget_tuple(config)
    if checkpoint is None:
        return None
    channels = checkpoint.checkpoint.get("channel_values")
    if not isinstance(channels, dict) or not TECHNICAL_FIELDS <= set(channels):
        raise ValueError("checkpoint state is missing technical fields")
    state = {field: channels[field] for field in TECHNICAL_FIELDS}
    _validate_state(state, thread_id)
    return state
