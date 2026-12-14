"""Operations behind the command line and the dashboard.

Everything here returns plain, JSON-ready dicts and lists, and works from a
fresh process: jobs come from the SQLite store and providers are rebuilt
from the configuration.

* ``jobs``: the history, logs, cancelling, cleaning up
* ``spending``: what jobs cost, where it went and who paid
* ``prices``: what hardware costs on every provider
* ``setup``: providers, the home, volumes, configuration
"""

from neocompute.admin.jobs import (
    cancel_job,
    cleanup,
    find_job,
    job_detail,
    job_dict,
    job_logs,
    list_jobs,
    refresh_job,
    refresh_unfinished,
)
from neocompute.admin.prices import compare_prices, offer_catalog
from neocompute.admin.setup import config_dict, home_status, plan_overview, providers_overview, set_home, volumes_overview
from neocompute.admin.spending import credits, spend, summary

__all__ = [
    "cancel_job", "cleanup", "compare_prices", "config_dict", "credits", "find_job", "home_status", "job_detail", "job_dict",
    "job_logs", "list_jobs", "offer_catalog", "plan_overview", "providers_overview", "refresh_job", "refresh_unfinished",
    "set_home", "spend", "summary", "volumes_overview",
]  # fmt: skip
