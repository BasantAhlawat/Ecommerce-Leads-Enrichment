from app.pipeline.input_processor import import_businesses, map_columns
from app.pipeline.normalizer import (
    extract_domain, find_duplicates, infer_city, is_non_official_domain, name_key, normalize_business,
    normalize_phone, normalize_url,
)


def test_name_key_strips_suffixes_and_punctuation():
    assert name_key("The ABC Dental, Inc.") == "abc dental"
    assert name_key("Smith & Sons Ltd") == "smith and sons"


def test_normalize_phone_e164():
    phone, digits = normalize_phone("(416) 555-1234", "CA")
    assert phone == "+14165551234"
    assert digits == "14165551234"


def test_normalize_url_and_domain():
    url = normalize_url("www.ABC.ca/?utm_source=gmb&x=1")
    assert url == "http://www.abc.ca/?x=1"
    assert extract_domain(url) == "abc.ca"
    assert normalize_url("not a url") == ""


def test_directory_domains_are_not_official():
    for d in ["facebook.com", "m.facebook.com", "yelp.ca", "www.yelp.com", "yellowpages.ca", "g.page",
              "maps.app.goo.gl", "instagram.com", "tripadvisor.co.uk"]:
        assert is_non_official_domain(extract_domain("https://" + d + "/x")), d
    assert not is_non_official_domain("abcdental.ca")


def test_infer_city():
    assert infer_city("123 King St W, Toronto, ON M5H 1A1, Canada") == "Toronto"
    assert infer_city("55 Queen St, Toronto, ON M5C 1R6") == "Toronto"


def test_duplicates_by_name_and_phone_or_address():
    a = normalize_business({"name": "ABC Dental", "phone": "416-555-1234", "address": "1 King St"}, 0)
    b = normalize_business({"name": "ABC Dental Inc.", "phone": "(416) 555 1234", "address": "other"}, 1)
    c = normalize_business({"name": "ABC Dental", "phone": "", "address": "1 King Street"}, 2)
    d = normalize_business({"name": "XYZ Salon", "phone": "416-555-1234"}, 3)
    dups = find_duplicates([a, b, c, d])
    assert dups == {1: 0, 2: 0}


def test_map_columns_aliases():
    mapping = map_columns(["Title", "Category", "Full Address", "Phone Number", "Website", "Stars", "Reviews", "URL"])
    assert mapping["name"] == "Title"
    assert mapping["address"] == "Full Address"
    assert mapping["phone"] == "Phone Number"
    assert mapping["rating"] == "Stars"
    assert mapping["review_count"] == "Reviews"
    assert mapping["maps_url"] == "URL"


def test_import_csv_preserves_original_values():
    csv = (
        "business_name,category,address,city,phone,website,rating,review_count,maps_url,custom\n"
        "ABC Dental,Dentist,123 King St,Toronto,416-555-1234,https://abc.ca,4.4,183,https://maps.google.com/?cid=1,keep me\n"
        "XYZ Salon,Hair Salon,55 Queen St,Toronto,416-555-9999,,4.7,92,https://maps.google.com/?cid=2,\n"
        "ABC Dental,Dentist,123 King St,Toronto,(416) 555-1234,,4.4,183,,\n"
    ).encode()
    result = import_businesses(csv, "leads.csv")
    assert len(result.businesses) == 3
    assert result.duplicates == {2: 0}
    assert result.rows[0]["custom"] == "keep me"
    assert result.rows[0]["phone"] == "416-555-1234"
    b = result.businesses[0]
    assert b.domain == "abc.ca" and b.rating == 4.4 and b.review_count == 183 and b.city == "Toronto"
