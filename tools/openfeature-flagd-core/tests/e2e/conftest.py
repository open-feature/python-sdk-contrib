import pytest

from openfeature.contrib.tools.flagd.core import FlagdCore
from openfeature.contrib.tools.flagd.testkit import load_testkit_flags
from openfeature.contrib.tools.flagd.testkit.steps import *  # noqa: F403


@pytest.fixture
def evaluator(request: pytest.FixtureRequest) -> FlagdCore:
    """Create a FlagdCore evaluator loaded with the flags of the scenario's feature."""
    scenario = getattr(request.node.obj, "__scenario__", None)
    core = FlagdCore()
    core.set_flags(load_testkit_flags(scenario.feature.filename if scenario else None))
    return core
