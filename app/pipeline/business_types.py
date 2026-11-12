"""The fixed set of business types (operating models). Classification and filters only use these labels."""
from __future__ import annotations

BUSINESS_TYPES: dict[str, str] = {
    "Manufacturer / Producer": "Creates or manufactures physical products",
    "Distributor / Wholesaler": "Purchases and supplies products to other businesses",
    "Retailer / Reseller": "Sells products to end customers",
    "Service Provider": "Provides services, expertise, or labor",
    "Platform / Marketplace": "Connects buyers, sellers, or service providers",
    "Product Developer / Provider": "Creates and sells digital or intellectual products, such as software",
    "Asset Owner / Lessor": "Earns revenue by renting or licensing access to assets",
    "Intermediary / Broker": "Facilitates transactions between parties for a commission",
}

# Labels used before the fixed list existed (saved filters / classifications).
LEGACY: dict[str, str] = {
    "product e-commerce": "Retailer / Reseller", "retailer": "Retailer / Reseller", "reseller": "Retailer / Reseller",
    "manufacturer": "Manufacturer / Producer", "producer": "Manufacturer / Producer",
    "distributor": "Distributor / Wholesaler", "wholesaler": "Distributor / Wholesaler",
    "marketplace": "Platform / Marketplace", "platform": "Platform / Marketplace",
    "hospital": "Service Provider", "clinic": "Service Provider", "pharmacy": "Retailer / Reseller",
    "diagnostic lab": "Service Provider", "agency": "Service Provider",
    "online course platform": "Product Developer / Provider", "digital product store": "Product Developer / Provider",
    "software / saas": "Product Developer / Provider",
    "broker": "Intermediary / Broker", "lessor": "Asset Owner / Lessor",
}


def canonical(label: str | None) -> str | None:
    """Exact (case-insensitive) match to a fixed type, or a known legacy label; otherwise None."""
    text = " ".join((label or "").split()).lower()
    for name in BUSINESS_TYPES:
        if name.lower() == text:
            return name
    return LEGACY.get(text)
