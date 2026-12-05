import pytest

pytest_plugins = ["pytester"]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    if call.when not in ("setup", "call") or item.get_closest_marker("live") is None:
        return
    from statmesh.core.http import RateLimited

    if call.excinfo is not None and call.excinfo.errisinstance(RateLimited):
        rep = outcome.get_result()
        rep.outcome = "skipped"
        rep.longrepr = (str(item.path), item.location[1] or 0, "Skipped: upstream rate limited")
