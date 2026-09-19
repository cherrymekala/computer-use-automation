"""Fake member data for the mock core-banking app.

Entirely invented. No real PII, no real account numbers, no real institution.
The brief is explicit that we should never use real credentials or real PII, and
a mock target is the only way to exercise the error taxonomy on demand.

The shape is chosen to make the interesting cases reachable:

  12345  a normal member with two accounts        -> the happy path
  22222  a member with NO savings account         -> a business outcome that is
                                                     not "not found"
  33333  a restricted member                      -> permission denial
  99999  does not exist                           -> "record not found"
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Account:
    number: str
    kind: str          # "Savings" | "Checking" | "Certificate"
    balance: float
    status: str        # "Active" | "Dormant"


@dataclass(frozen=True)
class Member:
    member_id: str
    name: str
    branch: str
    status: str        # "Active" | "Restricted"
    accounts: list[Account] = field(default_factory=list)

    @property
    def restricted(self) -> bool:
        return self.status == "Restricted"


MEMBERS: dict[str, Member] = {
    "12345": Member(
        member_id="12345",
        name="Dana Whitfield",
        branch="Riverside",
        status="Active",
        accounts=[
            Account("SAV-0001122", "Savings", 4812.55, "Active"),
            Account("CHK-0009341", "Checking", 1290.10, "Active"),
        ],
    ),
    "22222": Member(
        member_id="22222",
        name="Marcus Ilenko",
        branch="Northgate",
        status="Active",
        accounts=[
            Account("CHK-0004417", "Checking", 88.20, "Active"),
        ],
    ),
    "33333": Member(
        member_id="33333",
        name="Priya Raghunathan",
        branch="Riverside",
        status="Restricted",
        accounts=[
            Account("SAV-0007781", "Savings", 15230.00, "Active"),
        ],
    ),
    "45678": Member(
        member_id="45678",
        name="Tobias Okonjo",
        branch="Eastview",
        status="Active",
        accounts=[
            Account("SAV-0003310", "Savings", 220.75, "Dormant"),
            Account("CRT-0001904", "Certificate", 10000.00, "Active"),
        ],
    ),
}


def find_member(member_id: str) -> Member | None:
    return MEMBERS.get(member_id.strip())


_PREFIX = {"Savings": "SAV", "Checking": "CHK", "Certificate": "CRT"}


def open_account(member: Member, kind: str, balance: float) -> Account:
    """Actually add the account to the member's record.

    In-memory and reset per process, which is the right amount of persistence for
    a mock — but it has to be REAL persistence, not a confirmation screen over a
    no-op. The safety layer's central claim is "the irreversible step was stopped
    and nothing was created"; if creating an account changed nothing either way,
    that claim would be unfalsifiable and the whole demonstration would be
    theatre. The one thing a guardrail demo must not be is unverifiable.
    """
    number = f"{_PREFIX.get(kind, 'ACC')}-{len(member.accounts) + 1:07d}"
    account = Account(number, kind, balance, "Active")
    member.accounts.append(account)
    return account


def reset() -> None:
    """Restore the seeded state, so repeated demo runs start from the same place."""
    for member_id, seed in _SEED.items():
        MEMBERS[member_id].accounts[:] = list(seed)


#: Captured at import, before anything can have opened an account.
_SEED = {mid: list(m.accounts) for mid, m in MEMBERS.items()}
