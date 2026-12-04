"""Internal provenance for the trusted host's in-process evidence boundary.

This is not a sandbox or signature. Serialized/configured data and public
constructors cannot carry this capability. Arbitrary Python code execution
inside the trusted host is outside this boundary; protected cross-process
distribution must be independently authenticated by its owning deployment.
"""
from dataclasses import dataclass

_SEAL = object()


@dataclass(frozen=True)
class _Proof:
    seal: object
    kind: str
    key: tuple


def _attach(obj, kind: str, key: tuple):
    object.__setattr__(obj, "_proof", _Proof(_SEAL, kind, key))
    return obj


def _verified(obj, kind: str, key: tuple) -> bool:
    proof = getattr(obj, "_proof", None)
    return (type(proof) is _Proof and proof.seal is _SEAL
            and proof.kind == kind and proof.key == key)
