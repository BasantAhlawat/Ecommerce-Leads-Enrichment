from app.pipeline.extractors import (
    PeopleExtractor, classify_social, decode_cfemail, emails_from_text, extract_page, valid_email,
)
from app.pipeline.roles import get_role_config

PE = PeopleExtractor(get_role_config())


def names(hits):
    return {(h.name, h.role) for h in hits}


def test_email_regex_and_filters():
    hits = emails_from_text("Mail john.smith@abc.ca or logo@2x.png or test@example.com.", "u", "website")
    assert [h.email for h in hits] == ["john.smith@abc.ca"]
    assert valid_email("Info@ABC.ca") == "info@abc.ca"
    assert valid_email("0123456789abcdef0123@sentry.io") is None


def test_glued_text_after_email():
    hits = emails_from_text("Email: info@rooferstoronto.caLicensed & insured", "u", "website")
    assert [h.email for h in hits] == ["info@rooferstoronto.ca"]
    assert valid_email("info@rooferstoronto.calicensed") == "info@rooferstoronto.ca"
    assert valid_email("info@torontosurgery.comcall") == "info@torontosurgery.com"
    assert valid_email("hi@smile.dentist") == "hi@smile.dentist"
    assert valid_email("hi@abc.company") == "hi@abc.company"


def test_obfuscated_email():
    hits = emails_from_text("reach us: jane [at] abc [dot] ca", "u", "website")
    assert hits and hits[0].email == "jane@abc.ca"


def test_cfemail_decode():
    key = 0x42
    encoded = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in "a@b.ca")
    assert decode_cfemail(encoded) == "a@b.ca"


def test_classify_social():
    assert classify_social("https://www.linkedin.com/in/john-smith-123/") == "linkedin_person"
    assert classify_social("https://ca.linkedin.com/company/abc-dental") == "linkedin_company"
    assert classify_social("https://www.facebook.com/abcdental") == "facebook"
    assert classify_social("https://www.facebook.com/sharer/sharer.php?u=x") is None
    assert classify_social("https://instagram.com/p/xyz") is None
    assert classify_social("https://x.com/intent/tweet") is None
    assert classify_social("https://www.youtube.com/@abc") == "youtube"


def test_people_patterns():
    text = "\n".join([
        "Dr. John Smith, DDS - Owner",
        "Founded by Mary Jones in 1999.",
        "Sarah Lee is the General Manager of our clinic.",
        "Practice Manager: Tom Brown",
        "Meet Our Team",
        "Contact Us Today",
    ])
    found = names(PE.extract(text, "https://abc.ca/about", "website", "ABC Dental"))
    assert ("John Smith", "Owner") in found
    assert ("Mary Jones", "Founder") in found
    assert ("Sarah Lee", "General Manager") in found
    assert ("Tom Brown", "Practice Manager") in found
    assert not any(n in ("Meet Our Team", "Contact Us Today", "Our Team") for n, _ in found)


def test_clean_person_name_strips_layout_words():
    from app.pipeline.extractors import clean_person_name

    roofing = {"acores", "roofing", "ltd"}
    assert clean_person_name("Roofing Sam Botelho", roofing)[0] == "Sam Botelho"
    assert clean_person_name("Name Tim Dario", set())[0] == "Tim Dario"
    assert clean_person_name("Martin Jugenburg Before", set())[0] == "Martin Jugenburg"
    assert clean_person_name("Mike Roskies Yorkville", {"yorkville", "plastic", "surgery"})[0] == "Mike Roskies"
    assert clean_person_name("Professor Hung-Chi Chen", set())[0] == "Hung-Chi Chen"
    assert clean_person_name("Martin JugenburgDr", set()) is None
    assert clean_person_name("Plastic Surgeon", set()) is None
    assert clean_person_name("John Smith", {"smith", "dental"})[0] == "John Smith"
    assert valid_email("jdoe@airsculpt.com") is None


def test_people_card_layout():
    text = "Our Team\nJane Doe\nPractice Manager\nAlex Kim\nDental Hygienist"
    found = names(PE.extract(text, "u", "website", "ABC Dental"))
    assert ("Jane Doe", "Practice Manager") in found
    assert ("Alex Kim", "Staff") in found


def test_extract_page_jsonld_and_links():
    html = """
    <html><head><title>ABC Dental</title>
    <meta name="viewport" content="width=device-width">
    <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"Dentist","name":"ABC Dental","email":"info@abc.ca",
       "telephone":"+1 416 555 1234","founder":{"@type":"Person","name":"John Smith"},
       "sameAs":["https://www.facebook.com/abcdental","https://www.instagram.com/abcdental/"]}
    </script></head>
    <body><a href="/about">About</a> <a href="mailto:jane.miller@abc.ca?subject=hi">Email Jane</a>
    <a href="tel:4165551234">Call</a><p>&copy; 2020 ABC Dental</p></body></html>
    """
    page = extract_page(html, "https://abc.ca/", people_extractor=PE, business_name="ABC Dental", is_homepage=True)
    emails = {e.email for e in page.emails}
    assert {"info@abc.ca", "jane.miller@abc.ca"} <= emails
    assert ("https://abc.ca/about", "About") in page.links
    assert {s.platform for s in page.socials} == {"facebook", "instagram"}
    assert any(p.name == "John Smith" and p.role == "Founder" for p in page.people)
    assert "+14165551234" in page.phones
    assert page.homepage.has_viewport and page.homepage.has_tel_link and page.homepage.copyright_year == 2020
    assert "ABC Dental" in page.org_names
