from langgraph.pregel import Pregel

from agent.graph import graph


def test_placeholder() -> None:
    # TODO：在这里补充针对你自己的图和其他逻辑的真实单元测试。
    assert isinstance(graph, Pregel)
