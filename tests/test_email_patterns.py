from app.models import EmailHit, Person
from app.pipeline.email_discovery import business_email_domain, choose_best, generated_records, published_records
from app.pipeline.email_patterns import (
    classify_local, detect_pattern, generate_candidates, infer_domain_pattern, split_name,
)


def test_split_name():
    assert split_name("Dr. John A. Smith, DDS") == ("john", "smith")
    assert split_name("José Núñez") == ("jose", "nunez")


def test_generate_candidates():
    emails = [e for e, _ in generate_candidates("john", "smith", "abc.ca")]
    for expected in ["john@abc.ca", "john.smith@abc.ca", "jsmith@abc.ca", "johnsmith@abc.ca", "j.smith@abc.ca",
                     "smith.john@abc.ca"]:
        assert expected in emails


def test_detect_and_infer_pattern():
    assert detect_pattern("jane.smith", "jane", "smith") == "first.last"
    assert detect_pattern("msmith", "michael", "smith") == "flast"
    pattern, support, _ = infer_domain_pattern(["jane.smith@abc.ca", "michael.smith@abc.ca", "info@abc.ca"],
                                               ["Jane Smith", "Michael Smith"])
    assert pattern == "first.last" and support == 2
    pattern, support, _ = infer_domain_pattern(["anna.berg@abc.ca", "omar.haddad@abc.ca"], [])
    assert pattern == "first.last" and support == 0  # shape-only guess is weak


def test_classify_local():
    assert classify_local("info") == "generic"
    assert classify_local("reception2") == "generic"
    assert classify_local("john.smith") == "unknown"


def _person(name: str) -> Person:
    first, last = split_name(name)
    return Person(name=name, first_name=first, last_name=last, role="Owner")


def test_published_and_generated_records():
    hits = [EmailHit(email="jane.doe@abc.ca", source="https://abc.ca/team", source_type="website"),
            EmailHit(email="info@abc.ca", source="https://abc.ca/contact", source_type="website")]
    jane, john = _person("Jane Doe"), _person("John Smith")
    published = published_records(hits, [jane, john], "abc.ca")
    by_email = {r.email: r for r in published}
    assert by_email["jane.doe@abc.ca"].person_name == "Jane Doe"
    assert "person_domain_match" in by_email["jane.doe@abc.ca"].signals
    assert "generic_mailbox" in by_email["info@abc.ca"].signals

    generated, observed = generated_records(john, "abc.ca", published, [jane, john])
    assert observed == "first.last"
    assert generated[0].email == "john.smith@abc.ca"
    assert generated[0].pattern_observed and generated[0].source == "generated_from_pattern"
    assert all(r.status == "not_checked" for r in generated)  # never auto-verified
    assert not any(r.pattern_observed for r in generated[1:])


def test_business_email_domain():
    hits = [EmailHit(email="a@abcdental.com", source="u", source_type="website")]
    assert business_email_domain("abc.ca", hits) == "abcdental.com"
    assert business_email_domain("abc.ca", []) == "abc.ca"


def test_choose_best_skips_invalid():
    hits = [EmailHit(email="x@abc.ca", source="u", source_type="website")]
    recs = published_records(hits, [], "abc.ca")
    recs[0].status = "invalid"
    assert choose_best(recs, None) is None
