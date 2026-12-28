"""Paper-QA must index only its own directory, never the app's working directory.

The agent sends the text files it indexes to the embedding and LLM APIs, and
its index directory defaults to the current directory whatever
Settings.paper_directory says.
"""

from pathlib import Path

import pytest

from app.models import paperqa_agent
from app.services import agent_orchestrator

pytestmark = pytest.mark.skipif(
    not agent_orchestrator.PAPERQA_AGENT_API_AVAILABLE,
    reason="requires paper-qa>=5.0, which needs Python>=3.11",
)


def test_paperqa_agent_indexes_its_own_directory(tmp_path):
    agent = paperqa_agent.PaperQAAgent(api_key="test", paper_directory=tmp_path)
    assert Path(agent.settings.agent.index.paper_directory) == tmp_path


def test_orchestrator_indexes_an_empty_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(
        agent_orchestrator.AgentOrchestrator,
        "_resolve_paper_dir",
        staticmethod(lambda: tmp_path),
    )
    orchestrator = agent_orchestrator.AgentOrchestrator()
    indexed = Path(orchestrator.settings.agent.index.paper_directory)
    assert indexed.is_relative_to(tmp_path)
    assert list(indexed.iterdir()) == []
