"""Concrete adapters. Each only declares where the form lives and how a confirmation looks; the shared
engine does detection, filling and stopping. Selectors are deliberately broad so a minor ATS redesign falls
back to the generic label-based detector instead of mis-filling."""
from __future__ import annotations

import re

from job_agent.ats.base import AtsAdapter

GREENHOUSE = AtsAdapter(
    name="greenhouse",
    hosts=["boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"],
    form_scope="#application-form, #application_form, form#application, form[action*='applications']",
    confirm_rx=re.compile(r"thank you for applying|your application has been (submitted|received)", re.I),
    confirm_url_rx=re.compile(r"/confirmation|[?&]submitted=", re.I),
)
LEVER = AtsAdapter(
    name="lever",
    hosts=["jobs.lever.co", "jobs.eu.lever.co"],
    form_scope="#application-form, .application-form, form[action*='/apply']",
    confirm_rx=re.compile(r"application submitted|thanks for applying|we('ve| have) received your application", re.I),
    confirm_url_rx=re.compile(r"/thanks", re.I),
    apply_suffix="/apply",
    # the application itself is POSTed to .../apply; /parseResume (Lever reading an uploaded resume) and other
    # helper requests are not a submission (live finding 2026-12-15)
    submit_request_rx=re.compile(r"/apply/?(\?|$)", re.I),
)
ASHBY = AtsAdapter(
    name="ashby",
    hosts=["jobs.ashbyhq.com"],
    form_scope=".ashby-application-form-container, [class*='application-form'], form",   # largest match wins
    confirm_rx=re.compile(r"(thanks|thank you) for applying|application (was )?successfully submitted", re.I),
    apply_suffix="/application",
    submit_request_rx=re.compile(r"submit", re.I),
)
WORKDAY = AtsAdapter(
    name="workday",
    hosts=["*.myworkdayjobs.com", "*.myworkdaysite.com"],
    form_scope="[data-automation-id='applyFlowPage'], [data-automation-id*='applyFlow'], form",
    confirm_rx=re.compile(r"application (has been )?submitted|thank you for applying|successfully submitted", re.I),
)
GENERIC = AtsAdapter(name="generic", hosts=[], form_scope=None)

ADAPTERS = [GREENHOUSE, LEVER, ASHBY, WORKDAY]


def adapter_for(url: str, name: str | None = None) -> AtsAdapter:
    if name:
        for a in ADAPTERS + [GENERIC]:
            if a.name == name:
                return a
        raise ValueError(f"unknown adapter {name!r}")
    for a in ADAPTERS:
        if a.matches(url):
            return a
    return GENERIC
