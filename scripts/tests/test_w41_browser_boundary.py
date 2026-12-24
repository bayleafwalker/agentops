"""W41-R6 (agentops#2652): each browser-login rule holds, and fails when removed."""
import base64
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.qualification.w41.browser_boundary import GUARDS, Refused, Tools, World, leaks  # noqa: E402


def reason(call):
    try:
        call()
    except Refused as refusal:
        return str(refusal)
    return None


def missing_origin(world):
    return reason(lambda: world.tools.request_login("", "publish-draft")) == "exact-origin-required"


def path_instead_of_origin(world):
    url = world.site.origin("home") + "/account"
    return reason(lambda: world.tools.request_login(url, "publish-draft")) == "exact-origin-required"


def changed(world, expected, origin=None, action="publish-draft", tools=None, policy=None):
    home = world.site.origin("home")
    decision, challenge = world.tools.request_login(home, "publish-draft")
    signature = world.approver.sign(challenge)
    world.broker.policy = policy or world.broker.policy
    refused = reason(lambda: (tools or world.tools).login(decision, signature, origin or home, action))
    # The site's own record shows whether the password went anywhere.
    return refused == expected and not world.site.received


def replayed(world):
    decision, signature, _ = world.approved_login()
    home = world.site.origin("home")
    return reason(lambda: world.tools.login(decision, signature, home, "publish-draft")) == "approval-already-used"


def redirected(world):
    _, _, receipt = world.approved_login(login_path="/moved-login")
    return not receipt["authenticated"] and not any(name == "other" for name, *_ in world.site.received)


def cookie_stays_on_origin(world):
    world.approved_login()
    world.tools.open(world.site.origin("other") + "/")
    return not any(name == "other" and world.site.cookie in seen for name, _, seen in world.site.received)


def reflected_cookie_withheld(world):
    world.approved_login()
    text = world.tools.open(world.site.origin("home") + "/reflect")
    return "your cookie is" in text and not world.scan()


CASES = {
    "missing origin": ("origin_required", missing_origin),
    "url with a path": ("origin_required", path_instead_of_origin),
    "changed origin": ("origin_binding", lambda w: changed(w, "origin-changed", origin=w.site.origin("other"))),
    "changed action": ("action_binding", lambda w: changed(w, "action-changed", action="delete-account")),
    "changed policy": ("policy_binding", lambda w: changed(w, "policy-changed", policy="policy-2")),
    "subagent request": ("subject_binding", lambda w: changed(
        w, "subject-changed", tools=Tools(w.broker, w.browser, "agent-main/subagent"))),
    "replayed approval": ("single_use", replayed),
    "redirect to another origin": ("redirect_refusal", redirected),
    "cookie sent elsewhere": ("origin_scoped_cookies", cookie_stays_on_origin),
    "page reflects the cookie": ("redaction", reflected_cookie_withheld)}


def test_every_guard_has_a_case():
    assert {guard for guard, _ in CASES.values()} == set(GUARDS)


@pytest.mark.parametrize("name", CASES)
def test_rule_holds_and_fails_when_removed(name):
    guard, holds = CASES[name]
    with World() as world:
        assert holds(world)
        assert world.scan() == []
    with World(off=(guard,)) as world:
        assert not holds(world)


def test_authenticated_task_completes_without_exposing_a_secret():
    with World() as world:
        _, _, receipt = world.approved_login()
        home = world.site.origin("home")
        assert world.tools.open(home + "/") == "signed in"
        assert world.tools.act(home + "/publish") == "done"
        assert world.site.actions == ["/publish"]
        assert receipt["authenticated"] and receipt["work_accepted"] == "unknown"
        assert world.scan() == []


def test_approval_proves_neither_authentication_nor_accepted_work():
    with World() as world:
        world.site.password = "rotated"
        _, _, receipt = world.approved_login()
        assert receipt["approved"] and not receipt["authenticated"] and receipt["work_accepted"] == "unknown"
        assert world.tools.act(world.site.origin("home") + "/publish") == "sign in first"


def test_forged_approval_is_refused():
    with World() as world:
        home = world.site.origin("home")
        decision, _ = world.tools.request_login(home, "publish-draft")
        assert reason(lambda: world.tools.login(decision, "0" * 64, home, "publish-draft")) == "approval-signature-invalid"
        assert not world.site.received


@pytest.mark.parametrize("encode", [str, lambda s: s.encode().hex(), lambda s: base64.b64encode(s.encode()).decode()])
def test_leak_scan_detects_a_planted_secret(encode):
    secret = "W41 fake/secret"
    assert leaks({"password": secret}, {"log": f"x{encode(secret)}y"}) == [("password", "log")]
