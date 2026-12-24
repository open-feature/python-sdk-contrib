import pytest

from openfeature.contrib.tools.flagd.core.model import flag_store
from tests.e2e.step.config_steps import *  # noqa: F403
from tests.e2e.step.context_steps import *  # noqa: F403
from tests.e2e.step.event_steps import *  # noqa: F403
from tests.e2e.step.flag_step import *  # noqa: F403
from tests.e2e.step.provider_steps import *  # noqa: F403

# Python's JsonLogic raises ZeroDivisionError for x/0, where the other cores compute
# Infinity or NaN, so the flag never reaches resolve's non-finite metadata check
SKIPPED_SCENARIOS = {
    "Resolve with a non-finite computed number in metadata falls back to the default variant",
}


def pytest_collection_modifyitems(config, items):
    for item in items:
        scenario = getattr(getattr(item, "obj", None), "__scenario__", None)
        if scenario is not None and scenario.name in SKIPPED_SCENARIOS:
            item.add_marker(pytest.mark.skip(reason="JsonLogic raises on x/0"))


@pytest.fixture(autouse=True, scope="session")
def skip_schema_validation():
    # validation only logs warnings, and slows every provider init by ~0.4s
    # TODO: use validation mode OFF once available (open-feature/flagd#2112)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(flag_store, "validate_flag_configuration", lambda _config: [])
        yield
