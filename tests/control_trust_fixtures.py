"""Test-only helper for Controls accepted by Devflow's shared trust API."""

from execution_coordinator.discovery import IssueDocument, _attach_control_trust_evidence


def verified_control(document: IssueDocument) -> IssueDocument:
    """Represent a canonical verifier decision bound to this fixture snapshot."""

    return _attach_control_trust_evidence(document, decision="VERIFIED")


def untrusted_control(document: IssueDocument) -> IssueDocument:
    """Represent a canonical verifier rejection bound to this fixture snapshot."""

    return _attach_control_trust_evidence(document, decision="UNTRUSTED")
