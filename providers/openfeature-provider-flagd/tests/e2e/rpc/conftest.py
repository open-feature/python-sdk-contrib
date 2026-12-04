import pytest

from openfeature.contrib.provider.flagd.config import ResolverType
from tests.e2e.testfilter import TestFilter

resolver = ResolverType.RPC
feature_list = [
    "~targetURI",
    "~unixsocket",
    "~sync",
    "~metadata",
    "~deprecated",
    "~fractional-v1",
    "~fractional-v2",
    # flagd v0.19.0 in the v3.12.0 testbed image does not support resolve yet
    "~resolve",
    # event-payload steps for this are not bound yet
    "~change-event-excludes-unchanged",
]


def pytest_collection_modifyitems(config, items):
    test_filter = TestFilter(
        config, feature_list=feature_list, resolver=resolver.value, base_path=__file__
    )
    test_filter.filter_items(items)


@pytest.fixture()
def resolver_type() -> ResolverType:
    return resolver
