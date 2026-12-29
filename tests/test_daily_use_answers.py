"""Daily-use answer matching: GPA ranges, residence location, careers-site source, GPA vs degree classification."""
import job_agent.cli  # noqa: F401  (import order used across the suite)
from job_agent.answers import (FormField, classify_field, gpa_option, gpa_range, location_option, parse_gpa,
                               _how_heard_option)

O = lambda *labels: [{"label": x} for x in labels]          # noqa: E731
LOC = "San Jose, California, United States"


def test_parse_gpa():
    assert parse_gpa("3.95/4.0") == (3.95, 4.0)
    assert parse_gpa("3.95 out of 4") == (3.95, 4.0)
    assert parse_gpa("8.5") is None


def test_gpa_bins_and_open_ranges():
    assert gpa_option("3.95/4.0", O("Below 3.0", "3.0 - 3.49", "3.5 - 3.79", "3.8 - 4.0", "Prefer not to say")) == "3.8 - 4.0"
    assert gpa_option("3.95/4.0", O("3.0+", "3.5+", "3.9+")) == "3.9+"
    assert gpa_option("3.95/4.0", O("3.75-3.99", "4.0")) == "3.75-3.99"
    assert gpa_option("3.95/4.0", O("Above 3.5", "Below 3.5")) == "Above 3.5"
    assert gpa_option("3.95/4.0", O("3.95")) == "3.95"


def test_gpa_never_converts_scales_or_guesses():
    assert gpa_option("3.95/4.0", O("90–100% | First Class", "80–89%")) is None
    assert gpa_option("3.95/4.0", O("3.0 - 3.5", "Below 3.0")) is None
    assert gpa_option("3.95/5.0", O("3.8 - 4.0")) is None
    assert gpa_range("Prefer not to say") is None


def test_location_most_specific_option():
    assert location_option(LOC, O("San Francisco, CA", "San Jose, CA", "New York")) == "San Jose, CA"
    assert location_option(LOC, O("Bay Area", "Seattle")) == "Bay Area"
    assert location_option(LOC, O("United States", "Canada", "Other")) == "United States"
    assert location_option(LOC, O("US", "Outside US")) == "US"
    assert location_option(LOC, O("Amsterdam", "Aarhus")) is None
    assert location_option(LOC, O("United States - East", "United States - West")) is None


def test_bare_location_field_and_gpa_beats_degree():
    f = FormField(idx="1", tag="input", type="text", label="Location", required=True)
    assert classify_field(f)[1] == "location"
    g = FormField(idx="2", tag="checkbox_group", type="checkbox",
                  label="What is your cumulative GPA (on a 4.0 scale) for your most recent degree program?")
    assert classify_field(g)[1] == "gpa"
    p = FormField(idx="3", tag="select", type="select-one", label="What is your preferred location?")
    assert classify_field(p)[1] == "office_preference"
    h = FormField(idx="4", tag="select", type="select-one", label="How did you first learn about Affirm as an employer?")
    assert classify_field(h)[1] == "how_heard"


def test_careers_site_option_named_once():
    assert _how_heard_option("Company careers page", "company_site",
                             O("Affirm blog", "Affirm’s Career Site", "LinkedIn")) == "Affirm’s Career Site"
    assert _how_heard_option("Company careers page", "company_site", O("Career website", "Job board")) == "Career website"
    assert _how_heard_option("Company careers page", "company_site", O("Career site", "Careers page")) is None


def test_graduation_year_major_gpa_and_located_in():
    from job_agent.answers import Answers, resolve
    y = FormField(idx="5", tag="select", type="select-one",
                  label="What year did you graduate from your most recent degree program?")
    assert classify_field(y)[1] != "degree"
    mg = FormField(idx="6", tag="checkbox_group", type="checkbox", required=True,
                   label="What is your major GPA (on a 4.0 scale) for your most recent degree program?",
                   options=O("3.5 - 4.0", "Below 3.5"))
    assert classify_field(mg)[1] == "gpa"
    loc = FormField(idx="7", tag="select", type="select-one", label="Are you located in the UK?", name="question_1",
                    required=True, options=O("Yes", "No"))
    assert classify_field(loc)[1] == "located_in"
    ok = {"value": None, "status": "user_confirmed"}
    a = Answers({"identity": {"country_of_residence": {**ok, "value": "United States"}},
                 "known": {"gpa": {**ok, "value": "3.95/4.0"}}})
    r_mg, r_loc = resolve([mg, loc], a, "UK", None)
    assert r_mg.action == "needs_human" and "major GPA" in r_mg.reason
    assert r_loc.action == "fill" and r_loc.option == "No"
    us = FormField(idx="8", tag="select", type="select-one", label="Are you currently based in the United States?",
                   required=True, options=O("Yes", "No"))
    # US residency wording stays a sensitive (eligibility) question: the user answers it at submit
    assert resolve([us], a, "US", None)[0].action == "human_at_submit"
    city = FormField(idx="9", tag="select", type="select-one", label="Are you located in the Bay Area?",
                     required=True, options=O("Yes", "No"))
    assert resolve([city], a, "US", None)[0].action == "needs_human"


def test_where_are_you_currently_located_gets_the_full_location():
    f = FormField(idx="1", tag="input", type="text", label="Where are you currently located?", required=True)
    assert classify_field(f)[1] == "location"
    g = FormField(idx="2", tag="input", type="text", label="Where are you located (city)?")
    assert classify_field(g)[1] == "city"
