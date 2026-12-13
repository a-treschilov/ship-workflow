"""Fresh authorization fixture for repository budget tests."""

from lifecycle_fixtures import LifecycleFixture


def authorization():
    return {"approved_by": "user", "user_authorization": "Run this approved scope autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 3, "deadline_seconds": 86400}


class RepositoryBudgetFixture(LifecycleFixture):
    def enable_autonomy(self):
        self.c["autonomy"] = authorization()
        self.save("contract.json", self.c)
