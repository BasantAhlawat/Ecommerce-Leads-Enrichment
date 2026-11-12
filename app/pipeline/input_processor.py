"""Read CSV/XLSX uploads, map columns and normalize businesses."""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from app.models import Business
from app.pipeline.normalizer import (
    clean_text, domain_label, extract_domain, find_duplicates, normalize_business, normalize_url,
)

COLUMN_ALIASES: dict[str, list[str]] = {
    "name": ["business_name", "name", "title", "company", "company_name", "business", "place_name", "place", "store",
             "brand", "shop"],
    "category": ["category", "categories", "main_category", "business_category", "type", "category_name"],
    "address": ["address", "full_address", "street_address", "street", "location", "formatted_address"],
    "city": ["city", "town", "locality", "municipality"],
    "country": ["country", "country_code"],
    "phone": ["phone", "phone_number", "telephone", "tel", "international_phone_number", "phone_no", "phones"],
    "website": ["website", "site", "web", "website_url", "web_site", "homepage", "domain", "url_website", "url",
                "store_url", "shop_url", "link"],
    "rating": ["rating", "stars", "average_rating", "review_rating", "totalscore", "total_score", "score"],
    "review_count": ["review_count", "reviews", "reviews_count", "number_of_reviews", "user_ratings_total",
                     "total_reviews", "reviewscount", "num_reviews"],
    "maps_url": ["maps_url", "google_maps_url", "gmaps_url", "maps_link", "place_url", "url", "link"],
}


@dataclass
class ImportResult:
    columns: list[str]
    rows: list[dict[str, str]]
    businesses: list[Business]
    duplicates: dict[int, int] = field(default_factory=dict)
    column_map: dict[str, str] = field(default_factory=dict)

    @property
    def unique_count(self) -> int:
        return len(self.businesses) - len(self.duplicates)


def _slug(header: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(header).strip().lower()).strip("_")


_DOMAIN_LINE = re.compile(r"^(?:https?://)?(?:www\.)?[a-z0-9-]+(\.[a-z0-9-]+)+(/\S*)?$", re.I)


def _split_store_cell(fields: dict) -> None:
    """'Oura\nouraring.com' style cells: name on the first line, domain on the second."""
    raw = str(fields.get("name") or "")
    if "\n" not in raw:
        return
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) >= 2 and _DOMAIN_LINE.match(lines[-1]):
        fields["name"] = " ".join(lines[:-1])
        if not str(fields.get("website") or "").strip():
            fields["website"] = lines[-1]


def _name_from_website(url: str) -> str:
    host = extract_domain(normalize_url(url) or url)
    label = domain_label(host) if host else ""
    return re.sub(r"[-_]+", " ", label).strip().title() if label else ""


def map_columns(columns: list[str]) -> dict[str, str]:
    """Return canonical field -> original column name."""
    slugs = {_slug(c): c for c in columns}
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for canonical, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            original = slugs.get(alias)
            if original is not None and original not in used:
                mapping[canonical] = original
                used.add(original)
                break
    return mapping


def read_table(data: bytes, filename: str) -> pd.DataFrame:
    suffix = Path(filename).suffix.lower()
    if suffix in (".xlsx", ".xlsm", ".xls"):
        df = pd.read_excel(io.BytesIO(data), dtype=str, keep_default_na=False)
    elif suffix == ".csv":
        last_error: Exception | None = None
        for encoding in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                df = pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, encoding=encoding,
                                 sep=None, engine="python")
                break
            except (UnicodeDecodeError, pd.errors.ParserError) as exc:
                last_error = exc
        else:
            raise ValueError(f"Could not read CSV: {last_error}")
    else:
        raise ValueError("Unsupported file type. Upload .xlsx or .csv")
    df.columns = [str(c).strip() for c in df.columns]
    return df.fillna("")


def import_businesses(data: bytes, filename: str, default_country: str = "CA") -> ImportResult:
    df = read_table(data, filename)
    columns = list(df.columns)
    column_map = map_columns(columns)
    if "name" not in column_map and "website" not in column_map:
        raise ValueError(f"No business name or website column found. Columns: {columns}")
    if "website" in column_map and "maps_url" in column_map:
        # Some scrapers export the Maps link as "website"; swap if every value is a google maps link.
        websites = [v for v in df[column_map["website"]].astype(str) if v]
        if websites and all("google." in v and "/maps" in v for v in websites[:20]):
            column_map["maps_url"], column_map["website"] = column_map["website"], column_map["maps_url"]

    rows: list[dict[str, str]] = []
    businesses: list[Business] = []
    for idx, record in enumerate(df.to_dict(orient="records")):
        original = {col: str(record.get(col, "")) for col in columns}
        fields = {canonical: record.get(col, "") for canonical, col in column_map.items()}
        _split_store_cell(fields)
        if not clean_text(fields.get("name")) and fields.get("website"):
            fields["name"] = _name_from_website(str(fields["website"]))
        business = normalize_business(fields, idx, default_country)
        if not business.name:
            continue
        rows.append(original)
        businesses.append(business)
    return ImportResult(
        columns=columns,
        rows=rows,
        businesses=businesses,
        duplicates=find_duplicates(businesses),
        column_map=column_map,
    )
