"""One deal on one pull request: ask the agent for the launch, show it, and apply the answer."""
from __future__ import annotations

import argparse
import html
import re
import sys
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Optional

from . import evidence as ev
from . import marketplace
from .agent import Agent, AgentError, Reply, catalog, catalog_label
from .comment import code
from .config import Deal
from .github import GitHub
from .proposal import (MAX_CONCERNS, MAX_VALUE, TEXT_REQUEST, _changes, _digest, _flatten, _leaf, _show, _stage,
                       _usage, _version, check_proposal, launch_message, other_changes)
from .revenue import Stop
from .store import Store

if TYPE_CHECKING:
    from .launch import Aws

SESSION_LIFE = timedelta(hours=47)  # AWS ends sessions at 48 hours
# The only bucket the agent accepts files from, in the Sandbox catalog too. Each account writes under its own ID.
UPLOAD_BUCKET = "aws-partner-central-marketplace-ephemeral-writeonly-files"


class Flow:
    """One deal on one pull request."""

    def __init__(self, args: argparse.Namespace, deal: Deal, aws: Aws, github: GitHub, pull: int, now: datetime) -> None:
        self.deal, self.aws, self.github, self.pull, self.now = deal, aws, github, pull, now
        self.upload_bucket = args.upload_bucket or UPLOAD_BUCKET
        self.store = Store(aws.s3(), args.state_bucket, github.repository, pull, deal.workspace,
                           {deal.workspace: deal.opportunity_id})
        self._agent: Optional[Agent] = None

    @property
    def agent(self) -> Agent:
        self._agent = self._agent or self.aws.agent()
        return self._agent

    def say(self, body: str) -> None:
        self.github.comment(self.pull, body)

    def opportunity(self) -> dict[str, Any]:
        found = self.aws.selling().get_opportunity(Catalog=catalog(), Identifier=self.deal.opportunity_id)
        found.pop("ResponseMetadata", None)
        account = ((found.get("Customer") or {}).get("Account") or {}).get("AwsAccountId")
        if account != self.deal.customer_account_id:  # F3
            raise Stop(f"Opportunity {self.deal.opportunity_id} has customer account {account or 'missing'}, "
                       f"but the config file has {self.deal.customer_account_id}.")
        if _stage(found) == "Closed Lost":
            raise Stop(f"Opportunity {self.deal.opportunity_id} is Closed Lost.")
        return found

    def stage_now(self) -> str:
        try:
            return f"The opportunity's stage is now {code(_stage(self.opportunity()))}."
        except Exception:
            return "The opportunity's current stage could not be read."

    def propose(self, evidence: dict[str, Any], opportunity: dict[str, Any], correction: str = "") -> None:
        text = launch_message(self.deal.opportunity_id, ev.as_text(evidence))
        if correction:
            text = f"{text}\nThe deal owner asked for this correction to the last proposal: {correction}\n"
        document = self._evidence_file(evidence)
        try:
            reply, concerns = ask_for_launch(self.agent, text, document)
        except AgentError as error:
            # Asking changes nothing, so it is safe to ask again. The same evidence is in the text.
            print(f"launchproof: the agent could not use the evidence file, so it gets the text only: {error}", file=sys.stderr)
            reply, concerns = ask_for_launch(self.agent, text)
        self.publish(reply, evidence, opportunity, concerns)

    def publish(self, reply: Reply, evidence: dict[str, Any], opportunity: dict[str, Any], concerns: str = "",
                session_started: str = "") -> None:
        """Checks the agent's proposal, stores it, then shows it to the deal owner."""
        if len(reply.approvals) > 1:
            raise Stop("The agent proposed several changes at once, which LaunchProof does not support.")
        if reply.approvals:
            proposal = reply.approvals[0]
            fields = check_proposal(proposal, self.deal.opportunity_id)
        elif re.search(r"approv|confirm", reply.text, re.I):
            # The agent sometimes asks in words only. Then the one change offered is the stage, and
            # the owner's approval is sent back in words (see _approve).
            if _version(self.opportunity()) != _version(opportunity):
                raise Stop("The opportunity changed before anyone approved anything. Check it in Partner Central.")
            proposal = {"toolUseId": "", "toolName": TEXT_REQUEST,
                        "parameters": {"opportunityId": self.deal.opportunity_id, "stage": "Launched"}}
            fields = list(_flatten(proposal["parameters"]))
            concerns = "\n".join(part for part in (concerns, reply.text) if part)
        else:
            raise Stop("The agent did not ask for approval. It said: " + (reply.text[:600] or "nothing"))
        parameters = proposal.get("parameters")
        record = {
            "workspace": self.deal.workspace, "opportunity_id": self.deal.opportunity_id, "status": "pending",
            "session_id": reply.session_id, "tool_use_id": proposal["toolUseId"],
            "tool_name": str(proposal.get("toolName", "")), "parameters": parameters, "catalog": catalog(),
            "created_at": self.now.isoformat(), "opportunity_version": _version(opportunity), "evidence": evidence}
        record["code"] = _digest(record)
        if session_started:  # the agent's session ends 48 hours after it began, not after the last proposal
            record["session_started"] = session_started
        _, etag = self.store.load(self.deal.workspace)
        self.store.save(record, etag)
        self.store.log("requested", "launchproof", code=record["code"], parameters=parameters)
        self.say(self._request_body(record, fields, opportunity, concerns))

    def decide(self, record: dict[str, Any], etag: Optional[str], decision: str, note: str, person: str) -> int:
        if record["opportunity_id"] != self.deal.opportunity_id or record["code"] != _digest(record):
            raise Stop("The stored request does not match the config file.")
        if record.get("catalog", "Sandbox") != catalog():
            raise Stop("The catalog setting changed since this request was made.")
        opportunity = self.opportunity()
        if _stage(opportunity) == "Launched":
            raise Stop("The opportunity is already Launched.")
        expired = self.now - datetime.fromisoformat(record.get("session_started") or record["created_at"]) >= SESSION_LIFE
        if decision == "approve" and (expired or record["opportunity_version"] != _version(opportunity)):  # F18
            self.store.log("outdated_reply", person, code=record["code"])
            self.say(("The agent's session has expired" if expired else "The opportunity has changed since this request")
                     + ", so nothing was approved. Here is a new request.")
            self.propose(record["evidence"], opportunity)
            return 0

        # Claim the record first, so that two replies can never both act on it.
        status = {"approve": "approved", "reject": "rejected", "correct": "corrected"}[decision]
        record = {**record, "status": status, "decided_by": person, "decided_at": self.now.isoformat(), "note": note}
        self.store.save(record, etag)
        self.store.log(status, person, code=record["code"], note=note, parameters=record["parameters"])

        if decision == "approve":
            return self._approve(record)
        if decision == "correct":
            if expired:
                self.propose(record["evidence"], opportunity, note)
            elif not record["tool_use_id"]:  # a request in words has nothing to override
                self.propose(record["evidence"], opportunity, note)
            else:
                self._correct(record, opportunity, note)
            return 0
        if not expired and record["tool_use_id"]:  # nothing is waiting after a request in words
            self.agent.reject(record, note or "The deal owner rejected this change.")
            self._keep_session(record["session_id"])
        self.say(f"Rejected by {code(person)}. The opportunity was not changed.")
        return 0

    def _correct(self, record: dict[str, Any], opportunity: dict[str, Any], note: str) -> None:
        """Sends the correction as "override". The owner must still see the corrected fields before they apply (F15)."""
        reply = self.agent.override(record, (
            f"{note}\n\nThis corrects your proposal. It is not an approval. Create a new formal approval request with the "
            "corrected change, still moving the opportunity to Launched, and change nothing until it is approved."))
        concerns = ""
        if not reply.approvals:
            reply, concerns = ask_again(self.agent, reply), reply.text
        now = self.opportunity()
        if _version(now) != _version(opportunity):
            self.store.log("changed_without_approval", "Partner Central agent", code=record["code"])
            raise Stop("The opportunity changed after the correction, before anyone approved the new fields. "
                       "Check it in Partner Central.")
        same = reply.session_id == record["session_id"]
        self.publish(reply, record["evidence"], now, concerns,
                     (record.get("session_started") or record["created_at"]) if same else "")
        self._keep_session(record["session_id"])

    def _keep_session(self, session_id: str) -> None:
        """Adds the agent's conversation to the audit trail (N6). Never stops the flow."""
        try:
            self.store.save_session(session_id, self.agent.session(session_id))
        except Exception as error:
            print(f"launchproof: the agent session was not saved: {type(error).__name__}: {error}", file=sys.stderr)

    def _approve(self, record: dict[str, Any]) -> int:
        before = self.opportunity()
        if record["tool_use_id"]:
            reply = self.agent.approve(record)
        else:
            reply = self.agent.confirm(record["session_id"], (
                f"Approved. I am the deal owner. Change only the stage of opportunity {self.deal.opportunity_id} "
                "to Launched. This approval covers no other change."), record["decided_by"])
        self._keep_session(record["session_id"])
        opportunity = self.opportunity()
        stage = _stage(opportunity)
        if stage == "Launched":  # believe Partner Central, not the agent's words
            self.store.log("launched", record["decided_by"], code=record["code"])
            self.say(f"## 🚀 {code(self.deal.name)} is Launched\n\nApproved by {code(record['decided_by'])}. "
                     f"Partner Central confirms that {code(self.deal.opportunity_id)} is now {code(stage)}.\n\n"
                     + _changes(before, opportunity) +
                     "**Next:** link this month's AWS usage to the deal. Reply with the share that belongs to it:\n\n"
                     "```\n/launchproof share 100\n```")
            return 0
        if reply.approvals:
            self.publish(reply, record["evidence"], opportunity)
            return 0
        raise Stop("The agent accepted the approval, but the opportunity is not Launched. "
                   "It said: " + (reply.text[:600] or "nothing"))

    def _evidence_file(self, evidence: dict[str, Any]) -> Optional[dict[str, str]]:
        """Uploads the evidence for the agent, which only reads files from AWS's own bucket. The message
        text holds the same evidence, so a failed upload doesn't stop the request."""
        name, text = f"launchproof-{evidence['commit'][:12]}-{self.now:%Y%m%d%H%M%S}.txt", ev.as_text(evidence)
        self.store.save_evidence(name, text)
        try:
            key = f"{self.aws.account_id()}/{name}"
            version = self.aws.s3().put_object(Bucket=self.upload_bucket, Key=key, ContentType="text/plain",
                                               Body=text.encode()).get("VersionId")
            if not version:
                raise RuntimeError("the upload bucket returned no version ID, which the agent needs")
        except Exception as error:
            print(f"launchproof: the evidence file was not uploaded, so the agent gets the text only: {error}", file=sys.stderr)
            return None
        return {"filename": name, "s3Uri": f"s3://{self.upload_bucket}/{key}?versionId={version}"}

    def _aws_view(self) -> list[str]:
        """AWS's own stage for the deal, which can differ from the partner's."""
        try:
            found = self.aws.selling().get_aws_opportunity_summary(
                Catalog=catalog(), RelatedOpportunityIdentifier=self.deal.opportunity_id)
            stage = (found.get("LifeCycle") or {}).get("Stage")
        except Exception as error:
            print(f"launchproof: AWS's view of the deal is unavailable: {type(error).__name__}", file=sys.stderr)
            return []
        return [f"AWS's own stage for this deal: {code(stage)}", ""] if stage else []

    def _request_body(self, record: dict, fields: list[tuple[str, Any]], opportunity: dict, concerns: str) -> str:
        current: dict[str, set[str]] = {}
        for name, value in _flatten(opportunity):
            current.setdefault(_leaf(name), set()).add(_show(value))
        rows = []
        for name, value in fields:
            now = current.get(_leaf(name), set())
            rows.append(f"| {code(name, MAX_VALUE)} | {code(next(iter(now)), MAX_VALUE) if len(now) == 1 else '—'} "
                        f"| {code(_show(value), MAX_VALUE)} |")
        rows_ok = record["evidence"]["resources"]
        verified = sum(r["result"] == ev.VERIFIED for r in rows_ok)
        extra = other_changes(fields, opportunity)
        warning = ["**⚠️ This changes more than the stage. Check these before you approve:**", "",
                   *(f"- {code(item, MAX_VALUE)}" for item in extra), ""] if extra else []
        lines = [f"## 🚀 Approve the launch of {code(self.deal.name)}?", "",
                 f"@{self.deal.deal_owner}, the change was deployed and {verified} of {len(rows_ok)} resources "
                 "were confirmed to carry the tag. Nothing changes in Partner Central until you approve.", "",
                 *(["**This is a real deal (Live catalog). Approving changes it in Partner Central.**", ""]
                   if catalog() != "Sandbox" else []),
                 *self._aws_view(),
                 *marketplace.section(self.deal, opportunity, self.aws.marketplace),
                 *(["The agent asked in plain text, so it sent no list of fields. Approving tells it to change "
                    "only the stage. LaunchProof then reports every field that changed.", ""]
                   if record["tool_name"] == TEXT_REQUEST else []),
                 *warning,
                 "| Field | Now | Proposed |", "|---|---|---|", *rows, "",
                 *(["**The agent raised these points first. Read them before you approve:**", "",
                    *(f"> {code(line.replace('**', ''), MAX_VALUE)}<br>" for line in concerns[:MAX_CONCERNS].splitlines()
                      if line.strip()), ""] if concerns else []),
                 "AWS also sets the deal's target close date to the launch day.", "",
                 "Reply with one of these:", "", _usage(record["code"]), "",
                 f"<sub>{catalog_label()} catalog · tool {code(record['tool_name'])} · "
                 f"deployed commit {html.escape(record['evidence']['commit'][:12])}</sub>"]
        return "\n".join(lines) + "\n"


def ask_for_launch(agent: Agent, text: str, document: Optional[dict[str, str]] = None) -> tuple[Reply, str]:
    """Asks for a proposal. Returns it with any concerns the agent raised first.

    The real agent often lists what looks incomplete and asks how to proceed. It gets
    one follow-up. A person still sees its concerns and decides on the exact change.
    """
    reply = agent.ask(text, document=document)
    if reply.approvals:
        return reply, ""
    return ask_again(agent, reply), reply.text


def ask_again(agent: Agent, reply: Reply) -> Reply:
    return agent.ask("Submit the update to Launched now, and change nothing else, so that your formal approval "
                     "request is created. Don't ask for approval in text. This message is not an approval: the deal "
                     "owner will read the points you raised and decide on the formal request.",
                     reply.session_id)
