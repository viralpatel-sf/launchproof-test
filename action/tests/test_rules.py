import copy
import json
import random
from pathlib import Path

import pytest

from launchproof import ExpectedTag, PlanError, Status, evaluate
from launchproof.__main__ import main

FIXTURES = Path(__file__).parent / "fixtures"
KEY, VALUE = "aws-apn-id", "ra-abc123def4567"
EXPECTED = ExpectedTag(KEY, VALUE)
GOOD = {KEY: VALUE}


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def change(after=None, unknown=None, before=None, actions=("create",), type="aws_sqs_queue",
           name="q", provider="registry.terraform.io/hashicorp/aws", sensitive=None, **extra):
    return {"address": f"{type}.{name}", "mode": "managed", "type": type, "name": name,
            "provider_name": provider,
            "change": {"actions": list(actions), "before": before, "after": after,
                       "after_unknown": unknown or {}, "after_sensitive": sensitive or {}}, **extra}


def plan(*changes, default_tags=None, **extra):
    provider = {"name": "aws", "expressions": {"default_tags": default_tags} if default_tags else {}}
    resources = [{"mode": "managed", "type": c["type"], "name": c["name"], "provider_config_key": "aws"}
                 for c in changes]
    return {"format_version": "1.2", "planned_values": {}, "resource_changes": list(changes),
            "configuration": {"provider_config": {"aws": provider}, "root_module": {"resources": resources}},
            **extra}


def one(*args, plan_args=None, **kwargs):
    report = evaluate(plan(change(*args, **kwargs), **(plan_args or {})), EXPECTED)
    assert len(report.findings) == 1
    return report.findings[0], report.result


def statuses(report):
    return {f.address: f.status.value for f in report.findings}


# --- Real plans made by Terraform and the AWS provider ---

def test_real_default_tags_cover_resources():
    assert statuses(evaluate(load("default_tags"), EXPECTED)) == {
        "aws_autoscaling_group.web": "missing",  # does not inherit default_tags
        "aws_s3_bucket.data": "covered",
        "aws_sns_topic.events": "unknown",
        "aws_sqs_queue.jobs": "covered",
        "aws_sqs_queue_policy.jobs": "skipped",
    }


def test_real_plan_without_default_tag_fails():
    report = evaluate(load("missing"), EXPECTED)
    found = statuses(report)
    assert report.result == "fail"
    # Terraform calls these "known after apply", but they are simply missing.
    assert found["aws_s3_bucket.data"] == found["aws_sqs_queue.jobs"] == "missing"
    assert found["aws_sns_topic.events"] == "unknown"


def test_real_resource_tag_overriding_default_is_a_conflict():
    report = evaluate(load("conflict"), EXPECTED)
    bucket = next(f for f in report.findings if f.type == "aws_s3_bucket")
    assert (bucket.status, bucket.actual) == (Status.CONFLICT, "pc:otherproduct")


def test_real_tag_removed_from_live_resources():
    report = evaluate(load("removed"), EXPECTED)
    assert report.result == "fail"
    assert [(f.status, f.lost) for f in report.findings] == [(Status.MISSING, True)] * 2


def test_real_computed_defaults_warn_but_plain_provider_fails():
    assert statuses(evaluate(load("computed_defaults"), EXPECTED)) == {
        "aws_sqs_queue.q": "unknown",
        "module.m.aws_sqs_queue.c": "unknown",  # inherits the computed defaults
        "aws_sqs_queue.seed": "missing",
        "module.n.aws_sqs_queue.c": "missing",  # is passed the provider without defaults
    }


# --- F5: created or changed resources, final tags ---

@pytest.mark.parametrize("actions", [("create",), ("update",), ("delete", "create"), ("create", "delete")])
def test_written_resources_are_checked(actions):
    assert one({"tags_all": GOOD}, actions=actions) [1] == "pass"
    assert one({"tags_all": {"a": "b"}}, actions=actions)[1] == "fail"


@pytest.mark.parametrize("actions", [("no-op",), ("read",), ("delete",), ("forget",)])
def test_other_actions_are_ignored(actions):
    report = evaluate(plan(change({"tags_all": {}}, actions=actions)), EXPECTED)
    assert (report.findings, report.result) == ((), "pass")


def test_final_tags_are_used_not_the_resource_tags():
    assert one({"tags": {"a": "b"}, "tags_all": {"a": "b", **GOOD}})[0].status is Status.COVERED


@pytest.mark.parametrize("tags", [{}, {KEY: ""}, {KEY: None}, {KEY.upper(): VALUE}, None])
def test_absent_empty_or_wrong_case_key_is_missing(tags):
    assert one({"tags_all": tags})[0].status is Status.MISSING


def test_custom_key_and_value():
    tag = ExpectedTag("aws-apn-id-111122223333", "pc:abc")
    assert evaluate(plan(change({"tags_all": {tag.key: tag.value}})), tag).result == "pass"
    assert evaluate(plan(change({"tags_all": GOOD})), tag).result == "fail"


# --- F6: only this project's AWS resources ---

def test_data_sources_and_other_providers_are_ignored():
    data = {**change({"tags_all": {}}), "mode": "data"}
    other = change({"tags_all": {}}, name="x", provider="registry.terraform.io/hashicorp/google")
    lookalike = change({"tags_all": {}}, name="y", provider="example.com/nothashicorp/aws")
    assert evaluate(plan(data, other, lookalike), EXPECTED).findings == ()


# --- F7: untaggable and unknown ---

def test_untaggable_resource_never_fails():
    finding, result = one({"policy": "{}"}, type="aws_sqs_queue_policy")
    assert (finding.status, result) == (Status.SKIPPED, "pass")


def test_unknown_expected_key_warns_even_when_defaults_are_known():
    finding, result = one({"tags": {}}, {"tags": {KEY: True}, "tags_all": {KEY: True}})
    assert (finding.status, result) == (Status.UNKNOWN, "warn")


def test_unknown_value_on_another_key_does_not_hide_a_missing_tag():
    unknown = {"tags": {"arn": True}, "tags_all": {"arn": True}}
    assert one({"tags": {}, "tags_all": {}}, unknown)[0].status is Status.MISSING


def test_known_resource_tag_settles_unknown_defaults():
    refs = [{"tags": {"references": ["local.t"]}}]
    assert one({"tags": GOOD}, {"tags_all": True}, plan_args={"default_tags": refs})[0].status is Status.COVERED
    assert one({"tags": {KEY: "x"}}, {"tags_all": True}, plan_args={"default_tags": refs})[0].status is Status.CONFLICT


@pytest.mark.parametrize("default_tags, expected", [
    (None, Status.MISSING),
    ([{"tags": {"constant_value": {}}}], Status.MISSING),
    ([{"tags": {"references": ["var.tags"]}}], Status.MISSING),
    ([{"tags": {"references": ["local.tags"]}}], Status.UNKNOWN),
    ([{"tags": {"references": ["var.tags", "aws_sqs_queue.x.arn"]}}], Status.UNKNOWN),
])
def test_unknown_tags_all_depends_on_how_defaults_are_set(default_tags, expected):
    finding, _ = one({"tags": None}, {"tags_all": True}, plan_args={"default_tags": default_tags})
    assert finding.status is expected


def test_another_resource_can_prove_the_defaults_are_known():
    refs = [{"tags": {"references": ["local.tags"]}}]
    p = plan(change({"tags": None}, {"tags_all": True}, name="a"),
             change({"tags": {"x": "y"}, "tags_all": {"x": "y"}}, name="b"), default_tags=refs)
    assert statuses(evaluate(p, EXPECTED))["aws_sqs_queue.a"] == "missing"


def test_missing_configuration_warns_instead_of_guessing():
    p = plan(change({"tags": None}, {"tags_all": True}))
    del p["configuration"]
    assert evaluate(p, EXPECTED).result == "warn"


@pytest.mark.parametrize("provider_key, expected", [("aws", Status.MISSING), ("module.m:aws", Status.UNKNOWN)])
def test_provider_absent_from_configuration(provider_key, expected):
    p = plan(change({"tags": None}, {"tags_all": True}))
    p["configuration"]["provider_config"] = {}
    p["configuration"]["root_module"]["resources"][0]["provider_config_key"] = provider_key
    assert evaluate(p, EXPECTED).findings[0].status is expected


def test_indexed_module_addresses_find_their_provider():
    rc = change({"tags": None}, {"tags_all": True}, module_address='module.a["x.y]"].module.b[0]')
    p = plan(rc)
    inner = p["configuration"]["root_module"]
    p["configuration"]["root_module"] = {
        "module_calls": {"a": {"module": {"module_calls": {"b": {"module": inner}}}}}}
    assert evaluate(p, EXPECTED).findings[0].status is Status.MISSING


def test_awscc_warns_instead_of_being_silently_ignored():
    finding, result = one({"tags": []}, provider="registry.terraform.io/hashicorp/awscc")
    assert (finding.status, result) == (Status.UNKNOWN, "warn")


# --- Auto Scaling groups ---

def asg(tags, unknown=None, **kwargs):
    return one({"tag": tags}, unknown, type="aws_autoscaling_group", **kwargs)[0]


def block(value=VALUE, propagate=True, key=KEY):
    return {"key": key, "value": value, "propagate_at_launch": propagate}


@pytest.mark.parametrize("tags, unknown, expected", [
    ([block()], None, Status.COVERED),
    ([block(propagate=False)], None, Status.MISSING),
    ([block("other")], None, Status.CONFLICT),
    ([], None, Status.MISSING),
    (None, {"tag": True}, Status.UNKNOWN),
    ([{"key": KEY, "propagate_at_launch": True}], {"tag": [{"value": True}]}, Status.UNKNOWN),
    ([{"key": "arn", "propagate_at_launch": True}], {"tag": [{"value": True}]}, Status.MISSING),
])
def test_autoscaling_group(tags, unknown, expected):
    assert asg(tags, unknown).status is expected


def test_autoscaling_group_reports_a_lost_tag():
    assert asg([], before={"tag": [block()]}, actions=("update",)).lost


# --- F8: conflicts ---

def test_conflict_blocks_and_is_kept_apart_from_missing():
    finding, result = one({"tags_all": {KEY: "ra-zzzzzzzzzzzzz"}}, before={"tags_all": GOOD}, actions=("update",))
    assert (finding.status, finding.lost, result) == (Status.CONFLICT, True, "fail")


@pytest.mark.parametrize("sensitive", [{"tags_all": True}, {"tags_all": {KEY: True}}, {"tags": {KEY: True}}])
def test_sensitive_value_is_not_reported(sensitive):
    finding, _ = one({"tags_all": {KEY: "secret-value"}}, sensitive=sensitive)
    assert finding.status is Status.CONFLICT
    assert "secret-value" not in json.dumps(finding.to_dict())


# --- F9: same plan, same result ---

def test_result_does_not_depend_on_resource_order_and_plan_is_not_modified():
    p = load("missing")
    original, first = copy.deepcopy(p), evaluate(p, EXPECTED).to_dict()
    assert p == original
    for seed in range(5):
        random.Random(seed).shuffle(p["resource_changes"])
        assert evaluate(p, EXPECTED).to_dict() == first


# --- Plans that must never look like a pass ---

@pytest.mark.parametrize("bad", [
    [], None, {}, {"format_version": "2.0", "planned_values": {}},
    {"format_version": "1.0", "values": {}},  # state output, not a plan
    plan(errored=True), {**plan(), "resource_changes": [{"address": "x"}]}, {**plan(), "resource_changes": {"a": 1}},
])
def test_untrustworthy_plans_are_rejected(bad):
    with pytest.raises(PlanError):
        evaluate(bad, EXPECTED)


def test_partial_plan_warns():
    assert evaluate(plan(complete=False), EXPECTED).result == "warn"


@pytest.mark.parametrize("key, value", [("", "x"), ("x", ""), ("x", " y"), ("k" * 129, "v"), ("k", "v" * 257)])
def test_bad_expected_tag_is_rejected(key, value):
    with pytest.raises(ValueError):
        ExpectedTag(key, value)


# --- Command line ---

def test_cli_exit_codes(tmp_path, capsys):
    def run(content):
        path = tmp_path / "plan.json"
        path.write_text(content)
        return main([str(path), "--value", VALUE, "--json"])

    assert run(json.dumps(plan(change({"tags_all": GOOD})))) == 0
    assert json.loads(capsys.readouterr().out)["result"] == "pass"
    assert run(json.dumps(plan(change({"tags_all": {}})))) == 1
    assert run("not json") == 2
    assert run("{}") == 2
    broken = plan(change({"tags_all": {}}))
    broken["configuration"]["root_module"]["resources"] = [1]
    assert run(json.dumps(broken)) == 2  # a crash is not a normal failure
    assert main([str(tmp_path / "absent.json"), "--value", VALUE]) == 2
