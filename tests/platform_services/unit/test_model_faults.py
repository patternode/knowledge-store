import pytest

from knowledge_store.platform_services import model_faults


def named(name, base=Exception, **attrs):
    exc = type(name, (base,), {})("arn:aws:secret")
    for key, value in attrs.items():
        setattr(exc, key, value)
    return exc


@pytest.mark.parametrize("exc, kind", [
    (named("ExpiredTokenException"), "credentials"),
    (named("AuthenticationError"), "credentials"),
    (named("ProfileNotFound"), "setup"),
    (named("ClientError", response={"Error": {"Code": "AccessDeniedException"}}), "denied"),
    (named("ClientError", response={"Error": {"Code": "ThrottlingException"}}), "throttled"),
    (named("RateLimitError"), "throttled"),
    (named("HTTPError", code=429), "throttled"),
    (named("APIStatusError", status_code=529), "throttled"),
    (TimeoutError("slow"), "timeout"),
    (ConnectionResetError("reset"), "network"),
])
def test_a_fault_is_named_by_its_kind_and_never_by_its_text(exc, kind):
    assert model_faults.kind(exc) == kind
    assert model_faults.reason(exc) == model_faults.REASONS[kind] and "arn:" not in model_faults.reason(exc)


def test_a_fault_is_found_behind_the_exception_that_wraps_it():
    outer = RuntimeError("the event loop failed")
    outer.__cause__ = named("ModelThrottledException")
    assert model_faults.kind(outer) == "throttled"


@pytest.mark.parametrize("exc", [None, ValueError("bad"), named("ClientError", response={"Error": {}}), named("HTTPError", code=500),
                                 named("HTTPError", code="429"), named("Odd", response="text")])
def test_anything_else_has_no_reason_here(exc):
    assert model_faults.reason(exc) is None


def test_a_chain_that_loops_ends():
    a, b = ValueError("a"), ValueError("b")
    a.__context__, b.__context__ = b, a
    assert model_faults.kind(a) is None
