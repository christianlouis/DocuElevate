"""What the start page shows to visitors who are not signed in (#1537).

Every block that promises something depends on the configuration of the instance: the demo button on demo
mode, the free trial on packages with a trial, the prices on a configured payment provider.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.utils.features import feature_enabled
from app.utils.subscription import get_all_tiers
from app.utils.tribe_subscriptions import first_plan_id, tribe_billing_enabled
from app.views.account_nav import billing_configured

REPOSITORY_URL = "https://github.com/christianlouis/DocuElevate"
DOCS_URL = f"{REPOSITORY_URL}/blob/main/docs"
SELF_HOSTING_URL = f"{DOCS_URL}/SelfHosting.md"
FIRST_MONTH_URL = f"{DOCS_URL}/howto/FirstMonthSelfEmployed.md"


def build_public_start(db: Session) -> dict[str, Any]:
    """Return the template values of the public start page.

    ``trial_days`` is only set when a new account really starts with a trial; otherwise the button
    just offers an account. ``plans`` is empty while nothing can be bought.
    """
    show_prices = billing_configured()
    per_tribe = tribe_billing_enabled()
    plans = get_all_tiers(db) if show_prices or per_tribe else []

    trial_days = 0
    if per_tribe and plans:
        first = first_plan_id([str(plan["id"]) for plan in plans])
        trial_days = next(int(plan.get("trial_days") or 0) for plan in plans if plan["id"] == first)

    return {
        "demo": bool(settings.demo_mode),
        "trial_days": trial_days,
        "plans": plans if show_prices else [],
        "price_per_tribe": show_prices and per_tribe,
        "own_ai_key": bool(settings.ai_byok_enabled),
        "self_employed": feature_enabled("tax_and_deadlines"),
        "repository_url": REPOSITORY_URL,
        "self_hosting_url": SELF_HOSTING_URL,
    }
