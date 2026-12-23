"""
Prime Properties AI Concierge Engine
Provides entity extraction (location, budget, BHK, property type, listing purpose, PIN code),
conversation follow-up context, live SQLAlchemy property lookup, and weighted domain Q&A.
"""
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, selectinload

from models import Property

_UNIT_MULTIPLIERS = {
    "k": 1_000,
    "thousand": 1_000,
    "lac": 100_000,
    "lacs": 100_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "cr": 10_000_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
    "m": 1_000_000,
    "million": 1_000_000,
}

_COUNTRY_KEYWORDS = {
    "india": ("in", "India"),
    "uae": ("ae", "UAE"),
    "dubai": ("ae", "UAE"),
    "abu dhabi": ("ae", "UAE"),
    "usa": ("us", "USA"),
    "united states": ("us", "USA"),
    "america": ("us", "USA"),
    "uk": ("uk", "United Kingdom"),
    "united kingdom": ("uk", "United Kingdom"),
    "england": ("uk", "United Kingdom"),
    "canada": ("ca", "Canada"),
    "australia": ("au", "Australia"),
    "singapore": ("sg", "Singapore"),
    "france": ("fr", "France"),
    "germany": ("de", "Germany"),
    "switzerland": ("ch", "Switzerland"),
    "japan": ("jp", "Japan"),
}

_INDIAN_STATES = {
    "andhra pradesh", "arunachal pradesh", "assam", "bihar", "chhattisgarh",
    "goa", "gujarat", "haryana", "himachal pradesh", "jharkhand",
    "karnataka", "kerala", "madhya pradesh", "maharashtra", "manipur",
    "meghalaya", "mizoram", "nagaland", "odisha", "punjab", "rajasthan",
    "sikkim", "tamil nadu", "telangana", "tripura", "uttar pradesh",
    "uttarakhand", "west bengal", "chandigarh", "delhi", "jammu and kashmir",
    "ladakh", "lakshadweep", "puducherry",
}

_CITY_ALIASES: Dict[str, Tuple[str, List[str]]] = {
    "bengaluru": ("Bengaluru", ["Bengaluru", "Bangalore"]),
    "bangalore": ("Bengaluru", ["Bengaluru", "Bangalore"]),
    "whitefield": ("Whitefield", ["Whitefield"]),
    "indiranagar": ("Indiranagar", ["Indiranagar"]),
    "sadashivanagar": ("Sadashivanagar", ["Sadashivanagar"]),
    "koramangala": ("Koramangala", ["Koramangala"]),
    "jayanagar": ("Jayanagar", ["Jayanagar"]),
    "jp nagar": ("JP Nagar", ["JP Nagar"]),
    "lavelle road": ("Lavelle Road", ["Lavelle Road"]),
    "mangalore": ("Mangaluru", ["Mangaluru", "Mangalore"]),
    "mangaluru": ("Mangaluru", ["Mangaluru", "Mangalore"]),
    "mysore": ("Mysuru", ["Mysuru", "Mysore"]),
    "mysuru": ("Mysuru", ["Mysuru", "Mysore"]),
    "coorg": ("Coorg", ["Coorg", "Madikeri"]),
    "mumbai": ("Mumbai", ["Mumbai", "Worli", "Bandra"]),
    "worli": ("Worli", ["Worli"]),
    "bandra": ("Bandra", ["Bandra"]),
    "pune": ("Pune", ["Pune"]),
    "delhi": ("Delhi", ["Delhi", "New Delhi"]),
    "new delhi": ("New Delhi", ["New Delhi", "Delhi"]),
    "gurgaon": ("Gurugram", ["Gurugram", "Gurgaon"]),
    "gurugram": ("Gurugram", ["Gurugram", "Gurgaon"]),
    "noida": ("Noida", ["Noida"]),
    "hyderabad": ("Hyderabad", ["Hyderabad"]),
    "chennai": ("Chennai", ["Chennai"]),
    "kochi": ("Kochi", ["Kochi"]),
    "goa": ("Goa", ["Goa", "Assagao"]),
    "assagao": ("Assagao", ["Assagao"]),
    "jaipur": ("Jaipur", ["Jaipur"]),
    "kolkata": ("Kolkata", ["Kolkata"]),
    "ahmedabad": ("Ahmedabad", ["Ahmedabad"]),
    "dubai": ("Dubai", ["Dubai", "Palm Jumeirah", "Downtown Dubai"]),
    "london": ("London", ["London", "Chelsea", "Mayfair"]),
    "beverly hills": ("Beverly Hills", ["Beverly Hills"]),
    "los angeles": ("Los Angeles", ["Los Angeles"]),
    "miami": ("Miami Beach", ["Miami", "Miami Beach"]),
    "new york": ("New York", ["New York", "Manhattan", "Tribeca"]),
    "manhattan": ("Manhattan", ["Manhattan"]),
    "aspen": ("Aspen", ["Aspen"]),
    "paris": ("Paris", ["Paris"]),
    "toronto": ("Toronto", ["Toronto"]),
    "vancouver": ("Vancouver", ["Vancouver"]),
    "sydney": ("Sydney", ["Sydney"]),
    "melbourne": ("Melbourne", ["Melbourne"]),
    "singapore": ("Singapore", ["Singapore", "Nassim", "Sentosa Cove", "Orchard"]),
    "zurich": ("Zurich", ["Zurich"]),
    "geneva": ("Geneva", ["Geneva"]),
    "tokyo": ("Tokyo", ["Tokyo"]),
    "kyoto": ("Kyoto", ["Kyoto"]),
}


def _parse_amount(num_str: str, unit_str: Optional[str]) -> Optional[float]:
    try:
        clean = num_str.replace(",", "").strip()
        val = Decimal(clean)
        if unit_str:
            mult = _UNIT_MULTIPLIERS.get(unit_str.strip().lower(), 1)
            val *= Decimal(mult)
        fval = float(val)
        return fval if fval > 0 else None
    except (InvalidOperation, ValueError):
        return None


def extract_budget(msg: str) -> Tuple[Optional[float], Optional[float]]:
    """Parse budget constraints like 'under 2 Cr', 'above 50 Lakh', 'between 1 Cr and 3 Cr'."""
    text = msg.lower()
    unit_pat = r"(k|thousand|lacs?|lakhs?|cr|crores?|m|million)?"
    num_pat = r"(\d[\d,]*(?:\.\d+)?)"

    between_m = re.search(
        rf"(?:between|from)\s*[₹$]?\s*{num_pat}\s*{unit_pat}\s*(?:and|to|-)\s*[₹$]?\s*{num_pat}\s*{unit_pat}",
        text,
    )
    if between_m:
        low = _parse_amount(between_m.group(1), between_m.group(2) or between_m.group(4))
        high = _parse_amount(between_m.group(3), between_m.group(4))
        if low and high:
            return min(low, high), max(low, high)

    max_m = re.search(
        rf"(?:under|below|less than|max|maximum|upto|up to|within|budget(?:\s+of)?)\s*[₹$]?\s*{num_pat}\s*{unit_pat}",
        text,
    )
    if max_m:
        high = _parse_amount(max_m.group(1), max_m.group(2))
        if high:
            return None, high

    min_m = re.search(
        rf"(?:above|over|more than|min|minimum|starting(?:\s+at)?|at least)\s*[₹$]?\s*{num_pat}\s*{unit_pat}",
        text,
    )
    if min_m:
        low = _parse_amount(min_m.group(1), min_m.group(2))
        if low:
            return low, None

    return None, None


def extract_location(msg: str) -> Dict[str, Any]:
    text = msg.lower()
    pin_m = re.search(r"\b(\d{6})\b", text)
    pin_code = pin_m.group(1) if pin_m else None

    city_label = None
    city_terms: List[str] = []
    for kw in sorted(_CITY_ALIASES.keys(), key=len, reverse=True):
        if re.search(rf"\b{re.escape(kw)}\b", text):
            city_label, city_terms = _CITY_ALIASES[kw]
            break

    state_match = None
    for st in sorted(_INDIAN_STATES, key=len, reverse=True):
        if re.search(rf"\b{re.escape(st)}\b", text):
            state_match = st.title()
            break

    country_code = None
    country_name = None
    for ckw, (cc, cn) in sorted(_COUNTRY_KEYWORDS.items(), key=lambda kv: len(kv[0]), reverse=True):
        if re.search(rf"\b{re.escape(ckw)}\b", text):
            country_code, country_name = cc, cn
            break

    return {
        "pin_code": pin_code,
        "city_label": city_label,
        "city_terms": city_terms,
        "state": state_match,
        "country_code": country_code,
        "country_name": country_name,
    }


def extract_property_filters(msg: str) -> Dict[str, Any]:
    text = msg.lower()
    prop_type = None
    if any(w in text for w in ("office", "atelier", "workspace", "workstation", "coworking", "cabin")):
        prop_type = "OFFICE"
    elif any(w in text for w in ("commercial", "retail", "shop", "showroom", "tech park")):
        prop_type = "COMMERCIAL"
    elif any(w in text for w in ("villa", "penthouse", "apartment", "flat", "mansion", "bungalow", "residential", "bhk", "house", "home")):
        prop_type = "RESIDENTIAL"

    listing_type = None
    if re.search(r"\b(rent|rental|lease|monthly|for rent)\b", text):
        listing_type = "rent"
    elif re.search(r"\b(buy|sale|purchase|for sale|acquire)\b", text):
        listing_type = "sale"

    bhk_m = re.search(r"\b(\d+)\s*(?:bhk|bed|bedroom|bedrooms)\b", text)
    bedrooms = int(bhk_m.group(1)) if bhk_m else None

    min_price, max_price = extract_budget(text)
    loc = extract_location(text)

    is_property_search = bool(
        loc["pin_code"]
        or loc["city_label"]
        or loc["state"]
        or loc["country_code"]
        or prop_type
        or listing_type
        or bedrooms is not None
        or min_price is not None
        or max_price is not None
        or any(w in text for w in ("property", "properties", "estate", "estates", "listing", "listings", "available", "show me", "find"))
    )

    return {
        "is_property_search": is_property_search,
        "property_type": prop_type,
        "listing_type": listing_type,
        "bedrooms": bedrooms,
        "min_price": min_price,
        "max_price": max_price,
        **loc,
    }


def format_price_display(price: Any, country: Optional[str], listing_type: Optional[str]) -> str:
    try:
        num = float(price or 0)
    except (TypeError, ValueError):
        return "Price on Request"
    if num <= 0:
        return "Price on Request"
    is_rent = str(listing_type or "").strip().lower() == "rent"
    cc = str(country or "").strip().lower()
    suffix = "/mo" if is_rent else ""
    if cc == "in" or (not cc and num >= 100_000 and num != 4_850_000):
        if num >= 10_000_000:
            return f"₹{num / 10_000_000:.2f}".rstrip("0").rstrip(".") + f" Cr{suffix}"
        if num >= 100_000:
            return f"₹{num / 100_000:.2f}".rstrip("0").rstrip(".") + f" Lakh{suffix}"
        return f"₹{num:,.0f}{suffix}"
    if cc == "ae":
        return f"AED {num:,.0f}{suffix}"
    if cc == "uk":
        return f"£{num:,.0f}{suffix}"
    if cc in ("fr", "de"):
        return f"€{num:,.0f}{suffix}"
    if cc == "ch":
        return f"CHF {num:,.0f}{suffix}"
    if cc == "jp":
        return f"¥{num:,.0f}{suffix}"
    return f"${num:,.0f}{suffix}"


def _format_property_bullet(p: Property) -> str:
    ptype = str(getattr(p.property_type, "value", p.property_type) or "RESIDENTIAL").upper()
    price_str = format_price_display(p.price, p.country, p.listing_type)
    loc_parts = [x for x in (p.locality, p.city, p.state) if x]
    loc_str = ", ".join(dict.fromkeys(loc_parts)) if loc_parts else (p.address or "Prime Location")

    spec_bits = []
    if ptype == "OFFICE":
        area = p.carpet_area or p.area_sqft
        if area:
            spec_bits.append(f"{float(area):,.0f} sqft Carpet")
        if p.workstations is not None:
            spec_bits.append(f"{p.workstations} Seats")
        if p.cabins is not None:
            spec_bits.append(f"{p.cabins} Cabins")
        if p.possession_status:
            spec_bits.append(p.possession_status)
    else:
        if ptype == "RESIDENTIAL" and p.bedrooms:
            spec_bits.append(f"{p.bedrooms} BHK")
        area = p.super_builtup_area or p.carpet_area or p.area_sqft
        if area:
            spec_bits.append(f"{float(area):,.0f} sqft")
        if p.developer_name:
            spec_bits.append(p.developer_name)

    spec_summary = " | ".join(spec_bits)
    line = f"• **{p.title}** — {price_str}"
    if spec_summary:
        line += f" | {spec_summary}"
    line += f" ({loc_str}" + (f" - {p.zip_code}" if p.zip_code and p.zip_code not in ("00000", "400001") else "") + ")"
    return line


def _find_direct_property_match(db: Session, msg: str) -> Optional[Property]:
    cleaned = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", msg.lower())).strip()
    if len(cleaned) < 4:
        return None
    # Check if any DB property title or project_name appears in user message
    candidates = db.query(Property).options(selectinload(Property.owner)).limit(120).all()
    for p in candidates:
        title_l = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", (p.title or "").lower())).strip()
        proj_l = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", (p.project_name or "").lower())).strip()
        if title_l and len(title_l) >= 5 and title_l in cleaned:
            return p
        if proj_l and len(proj_l) >= 5 and proj_l in cleaned:
            return p
    return None


def _build_direct_property_reply(p: Property) -> Tuple[str, List[Dict[str, str]]]:
    ptype = str(getattr(p.property_type, "value", p.property_type) or "RESIDENTIAL").upper()
    price_str = format_price_display(p.price, p.country, p.listing_type)
    lines = [f"🏛️ **{p.title}** — **{price_str}** ({(p.listing_type or 'sale').title()})"]
    loc_bits = [x for x in (p.address, p.locality, p.city, p.state, p.zip_code) if x]
    if loc_bits:
        lines.append(f"📍 **Location**: {', '.join(dict.fromkeys(loc_bits))}")
    if p.developer_name or p.project_name:
        lines.append(f"🏗️ **Project / Developer**: {' • '.join(x for x in (p.project_name, p.developer_name) if x)}")
    if ptype == "OFFICE":
        area = p.carpet_area or p.area_sqft
        if area:
            pps = f" (₹{p.price_per_sqft:,.2f}/sqft)" if p.price_per_sqft else ""
            lines.append(f"📐 **Carpet Area**: {float(area):,.0f} sqft{pps}")
        details = [x for x in (
            f"Status: {p.possession_status}" if p.possession_status else None,
            f"Floor: {p.floor_info}" if p.floor_info else None,
            f"Furnishing: {p.furnishing_status}" if p.furnishing_status else None,
            f"Workstations: {p.workstations}" if p.workstations is not None else None,
            f"Cabins: {p.cabins}" if p.cabins is not None else None,
            f"Meeting Rooms: {p.meeting_rooms}" if p.meeting_rooms is not None else None,
            f"Parking: {p.car_parking}" if p.car_parking else None,
        ) if x]
        if details:
            lines.append("• " + " | ".join(details))
    else:
        area = p.super_builtup_area or p.carpet_area or p.area_sqft
        if area:
            pps = f" (₹{p.price_per_sqft:,.2f}/sqft)" if p.price_per_sqft else ""
            lines.append(f"📐 **Area**: {float(area):,.0f} sqft{pps}")
        details = [x for x in (
            f"{p.bedrooms} BHK" if (ptype == "RESIDENTIAL" and p.bedrooms) else None,
            f"Floor: {p.floor_info}" if p.floor_info else None,
            f"Facing: {p.facing}" if p.facing else None,
            f"Status: {p.possession_status}" if p.possession_status else None,
            f"Furnishing: {p.furnishing_status}" if p.furnishing_status else None,
            f"Parking: {p.car_parking}" if p.car_parking else None,
        ) if x]
        if details:
            lines.append("• " + " | ".join(details))

    search_q = p.city or p.title
    actions = [
        {"label": "🔍 View Listing", "action": "search", "query": p.title},
        {"label": "🎥 4K Walkthrough", "action": "launch_tour", "title": p.title},
        {"label": "💬 Inquire via WhatsApp", "action": "whatsapp", "text": f"Hi, I am interested in {p.title} ({search_q})."},
    ]
    return "\n\n".join(lines), actions


# Weighted Domain Knowledge Base
_KNOWLEDGE_TOPICS: List[Dict[str, Any]] = [
    {
        "id": "sr_guidance",
        "phrases": ["guidance value", "circle rate", "kaveri 2.0", "kaveri", "stamp duty", "registration fee", "sr rate", "sr valuation"],
        "keywords": ["stamp", "guidance", "circle", "registration", "valuation", "cess", "surcharge", "sub-registrar", "district"],
        "reply": (
            "🏛️ **Karnataka Kaveri 2.0 SR Guidance Value & Stamp Duty**\n\n"
            "• **Stamp Duty**: 5% on properties above ₹45 Lakh (3% between ₹21–45 Lakh, 2% up to ₹20 Lakh).\n"
            "• **Surcharge & Cess**: 10% surcharge + 2% cess on stamp duty (effective ~5.6% total stamp duty above ₹45 Lakh).\n"
            "• **Registration Fee**: 1% of property value.\n"
            "• **Coverage**: Real-time guidance rates across all 31 Karnataka districts (Bengaluru Urban, Mysuru, Mangaluru, Belagavi, etc.)."
        ),
        "actions": [
            {"label": "🏛️ Open SR Calculator", "action": "navigate", "url": "/investment-dashboard#sr-valuation-tool"},
            {"label": "📊 Investment Dashboard", "action": "navigate", "url": "/investment-dashboard"},
        ],
    },
    {
        "id": "foreign_nri",
        "phrases": ["foreign buyer", "foreign citizen", "nri", "oci", "fema", "power of attorney", "repatriation", "form 15ca"],
        "keywords": ["foreign", "nri", "oci", "fema", "rbi", "poa", "embassy", "consular", "repatriate", "nre", "nro", "overseas", "passport"],
        "reply": (
            "🌍 **Foreign Investor & NRI / OCI Acquisition Guide**\n\n"
            "• **Eligible Assets (FEMA & RBI)**: NRIs, OCIs, and eligible foreign buyers can acquire residential & commercial properties (excluding agricultural land, plantations, and farmhouses without RBI approval).\n"
            "• **Banking & Remittance**: Fund purchases via NRE, NRO, or FCNR accounts or inward banking remittance.\n"
            "• **Repatriation**: Sale proceeds of up to 2 residential properties can be repatriated via Form 15CA / 15CB.\n"
            "• **Remote Closing**: Execute registration remotely using Embassy/Consular attested Power of Attorney (POA)."
        ),
        "actions": [
            {"label": "🌍 Foreign Buyer Guide", "action": "navigate", "url": "/foreign-investors"},
            {"label": "📋 FEMA Dossier", "action": "navigate", "url": "/foreign-investors#fema-dossier"},
            {"label": "🏰 Foreign-Eligible Homes", "action": "navigate", "url": "/properties.html"},
        ],
    },
    {
        "id": "virtual_tour",
        "phrases": ["virtual tour", "4k video", "4k walkthrough", "8k walkthrough", "digital twin", "video tour"],
        "keywords": ["tour", "walkthrough", "4k", "8k", "video", "3d", "flythrough", "virtual"],
        "reply": (
            "🎥 **AI 4K / 8K Digital Twin Walkthroughs**\n\n"
            "Experience architectural walkthroughs of flagship residences from anywhere in the world. Launch an instant showcase tour or request a live curator-guided video inspection."
        ),
        "actions": [
            {"label": "🎥 Launch 4K Tour", "action": "launch_tour", "title": "The Bel-Air Glass Pavilion"},
            {"label": "🏰 Browse Estates", "action": "navigate", "url": "/properties.html"},
        ],
    },
    {
        "id": "owner_listing",
        "phrases": ["add property", "add new property", "list my property", "register property", "edit property", "upload images", "price per sqft"],
        "keywords": ["list", "register", "upload", "owner", "lakh", "crore", "pin code", "edit", "sell my"],
        "reply": (
            "📝 **Listing & Managing Properties on Prime Property**\n\n"
            "• **Flexible Price Input**: Enter amounts numerically (`4850000`) or in Indian units (`50 Lakh`, `1.5 Cr`, `2.5 Crores`)—converted automatically.\n"
            "• **Structured Specs**: Enter Super Built-Up Area, Carpet Area (with automatic `₹/sqft` calculation), Developer, Project, Floor, Facing, Lifts, and Parking.\n"
            "• **Private Office / Atelier**: Select `Private Office / Atelier` to enter workstations, cabins, meeting rooms, and office amenities.\n"
            "• **Location**: Select Country, State / UT, City / Town, Locality, and 6-digit Indian PIN code."
        ),
        "actions": [
            {"label": "🏠 Owner Portal", "action": "navigate", "url": "/owner-profile"},
            {"label": "🏰 View Live Listings", "action": "navigate", "url": "/properties.html"},
        ],
    },
    {
        "id": "viewing",
        "phrases": ["book viewing", "book a viewing", "private tour", "schedule visit", "site visit", "in-person visit"],
        "keywords": ["viewing", "visit", "appointment", "inspection", "schedule", "book"],
        "reply": (
            "📅 **Private Property Viewings & Concierge Tours**\n\n"
            "Click **View Details** on any listing card to browse the owner's full photo gallery and submit a viewing request (In-Person Visit or Private Video Tour), or book a bespoke tour directly through our Client Services desk."
        ),
        "actions": [
            {"label": "🏰 Explore Listings", "action": "navigate", "url": "/properties.html"},
            {"label": "📅 Book Private Tour", "action": "navigate", "url": "/service#private-viewing"},
            {"label": "💬 WhatsApp Concierge", "action": "whatsapp", "text": "I would like to schedule a private property viewing."},
        ],
    },
    {
        "id": "maintenance",
        "phrases": ["service request", "maintenance request", "submit ticket", "facility management"],
        "keywords": ["maintenance", "repair", "plumbing", "plumb", "electric", "electrical", "ticket", "issue", "cleaning"],
        "reply": (
            "🛠️ **Estate Maintenance & Client Services**\n\n"
            "Submit priority maintenance, engineering, or concierge work orders through our Client Services Portal and track live status updates on your Service Dashboard."
        ),
        "actions": [
            {"label": "🛠️ Submit Service Request", "action": "navigate", "url": "/service"},
            {"label": "📋 Service Dashboard", "action": "navigate", "url": "/service-requests"},
        ],
    },
    {
        "id": "pricing_plans",
        "phrases": ["pricing plan", "subscription plan", "membership", "advisory fee", "how much does it cost"],
        "keywords": ["pricing", "subscription", "plan", "plans", "fee", "membership", "sovereign", "presidential", "dynasty"],
        "reply": (
            "🏷️ **Prime Advisory Membership Tiers**\n\n"
            "• **Sovereign Advisory**: ₹1,250/mo — curated alerts, SR rate access, and advisory support.\n"
            "• **Presidential Portfolio**: ₹3,150/mo — priority off-market access, NRI FEMA desk, and dedicated curator.\n"
            "• **Royal Dynasty Trust**: Bespoke multi-generational estate & wealth structuring."
        ),
        "actions": [
            {"label": "🏷️ Compare Plans", "action": "navigate", "url": "/pricing"},
            {"label": "⚡ Subscribe Now", "action": "navigate", "url": "/pricing#payment-section"},
        ],
    },
    {
        "id": "investment_roi",
        "phrases": ["rental yield", "roi", "capital appreciation", "investment return", "capital gains", "tax"],
        "keywords": ["roi", "yield", "return", "investment", "appreciation", "tax", "ltcg", "analytics"],
        "reply": (
            "📈 **Prime Real Estate Investment & Yield Insights**\n\n"
            "• **Bengaluru & Mumbai Ultra-Prime**: Typically 3.2%–4.5% residential rental yield and 7%–9% grade-A commercial/office yield.\n"
            "• **Analytics & Valuation**: Compare district-level Kaveri 2.0 guidance rates, price-per-sqft benchmarks, and portfolio appreciation in our Investment Dashboard."
        ),
        "actions": [
            {"label": "📊 Investment Dashboard", "action": "navigate", "url": "/investment-dashboard"},
            {"label": "🏛️ SR Guidance Tool", "action": "navigate", "url": "/investment-dashboard#sr-valuation-tool"},
        ],
    },
    {
        "id": "contact",
        "phrases": ["contact us", "phone number", "email address", "office address", "headquarters", "talk to advisor", "speak to agent"],
        "keywords": ["contact", "phone", "call", "email", "support", "headquarters", "advisor", "broker", "agent", "whatsapp"],
        "reply": (
            "📞 **Global Headquarters & Concierge Desks**\n\n"
            "• **Bengaluru Flagship**: +91 (80) 4120-7799\n"
            "• **Dubai Desk**: +971 (4) 388-9900\n"
            "• **Email**: concierge@primeproperties.com"
        ),
        "actions": [
            {"label": "📞 Call Concierge", "action": "call", "phone": "+918041207799"},
            {"label": "💬 WhatsApp Advisory", "action": "whatsapp", "text": "Hello Prime Advisory, I would like to speak with an advisor."},
        ],
    },
]


def _score_knowledge_topic(msg: str) -> Tuple[Optional[Dict[str, Any]], int]:
    text = msg.lower()
    best_topic = None
    best_score = 0
    for topic in _KNOWLEDGE_TOPICS:
        score = 0
        for ph in topic["phrases"]:
            if ph in text:
                score += 4
        for kw in topic["keywords"]:
            if re.search(rf"\b{re.escape(kw)}\b", text):
                score += 2
        if score > best_score:
            best_score = score
            best_topic = topic
    return (best_topic, best_score) if best_score >= 2 else (None, 0)


def _run_property_search(db: Session, filters: Dict[str, Any]) -> Tuple[str, List[Dict[str, str]]]:
    q = db.query(Property).options(selectinload(Property.owner))
    applied_desc = []

    if filters.get("property_type"):
        q = q.filter(Property.property_type == filters["property_type"])
        applied_desc.append(
            "Private Office / Atelier" if filters["property_type"] == "OFFICE" else filters["property_type"].title()
        )
    if filters.get("listing_type"):
        q = q.filter(func.lower(Property.listing_type) == filters["listing_type"])
        applied_desc.append(f"For {filters['listing_type'].title()}")
    if filters.get("bedrooms") is not None:
        q = q.filter(Property.bedrooms == filters["bedrooms"])
        applied_desc.append(f"{filters['bedrooms']} BHK")
    if filters.get("country_code"):
        cc = filters["country_code"]
        q = q.filter(or_(func.lower(Property.country) == cc, func.upper(Property.state) == cc.upper()))
        applied_desc.append(filters.get("country_name") or cc.upper())
    if filters.get("state"):
        q = q.filter(Property.state.ilike(f"%{filters['state']}%"))
        applied_desc.append(filters["state"])
    if filters.get("city_terms"):
        city_ors = []
        for term in filters["city_terms"]:
            city_ors.append(Property.city.ilike(f"%{term}%"))
            city_ors.append(Property.locality.ilike(f"%{term}%"))
            city_ors.append(Property.address.ilike(f"%{term}%"))
        q = q.filter(or_(*city_ors))
        applied_desc.append(filters["city_label"])
    if filters.get("pin_code"):
        q = q.filter(Property.zip_code.ilike(f"%{filters['pin_code']}%"))
        applied_desc.append(f"PIN {filters['pin_code']}")
    if filters.get("min_price") is not None:
        q = q.filter(Property.price >= filters["min_price"])
        applied_desc.append(f"Above {format_price_display(filters['min_price'], filters.get('country_code') or 'in', None)}")
    if filters.get("max_price") is not None:
        q = q.filter(Property.price <= filters["max_price"])
        applied_desc.append(f"Under {format_price_display(filters['max_price'], filters.get('country_code') or 'in', None)}")

    props = q.order_by(Property.id.desc()).limit(5).all()
    header_label = " • ".join(dict.fromkeys(applied_desc)) if applied_desc else "Curated Portfolio"

    search_q = filters.get("city_label") or filters.get("pin_code") or filters.get("state") or ""
    actions: List[Dict[str, str]] = []
    if filters.get("country_code"):
        actions.append({"label": f"🏰 Explore {filters.get('country_name') or 'Portfolio'}", "action": "navigate", "url": f"/properties.html?country={filters['country_code']}"})
    elif search_q:
        actions.append({"label": f"🔍 View {search_q} Listings", "action": "search", "query": search_q})
    else:
        actions.append({"label": "🏰 Browse All Estates", "action": "navigate", "url": "/properties.html"})
    actions.append({"label": "💬 WhatsApp Advisor", "action": "whatsapp", "text": f"Inquiring about: {header_label}"})

    if props:
        bullets = "\n".join(_format_property_bullet(p) for p in props)
        reply = f"📍 **{header_label} — Matching Properties ({len(props)} shown)**:\n\n{bullets}\n\nClick **View Details** on any card to see full photos, floor/parking specs, and book a viewing."
        return reply, actions

    reply = (
        f"📍 **{header_label}**\n\n"
        "No exact matching public listings were found for those criteria right now. "
        "Try broadening your budget or location, or connect with our advisory desk for off-market pocket estates."
    )
    return reply, actions


def generate_chat_response(db: Session, message: str, history: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    raw_msg = (message or "").strip()
    msg_l = raw_msg.lower()

    def build(reply: str, actions: List[Dict[str, str]]) -> Dict[str, Any]:
        return {
            "status": "success",
            "reply": reply,
            "quick_actions": actions,
            "timestamp": datetime.utcnow().isoformat(),
        }

    # 1. Greetings / Help / Thanks
    if not raw_msg or re.fullmatch(r"(hi+|hello+|hey+|namaste|greetings|good\s+(?:morning|afternoon|evening))[!.\s]*", msg_l):
        return build(
            "✨ **Welcome to Prime Properties AI Concierge**.\n\n"
            "Ask me anything naturally—for example:\n"
            "• *\"Show 3 BHK villas in Bengaluru under 3 Cr\"*\n"
            "• *\"Private Office / Atelier for rent in Lavelle Road\"*\n"
            "• *\"Properties near PIN 560066\"*\n"
            "• *\"Karnataka stamp duty & Kaveri 2.0 guidance value\"*\n"
            "• *\"How can NRIs / foreign buyers purchase remotely?\"*",
            [
                {"label": "🏰 Browse Estates", "action": "navigate", "url": "/properties.html"},
                {"label": "🏛️ SR Calculator", "action": "navigate", "url": "/investment-dashboard#sr-valuation-tool"},
                {"label": "🌍 NRI / Foreign Guide", "action": "navigate", "url": "/foreign-investors"},
            ],
        )

    if any(p in msg_l for p in ("what can you do", "help me", "capabilities", "commands")):
        return build(
            "🤖 **How I Can Help You**\n\n"
            "1. **Live Property Search**: Filter by city, state, country, 6-digit PIN code, BHK, budget (`Lakh` / `Cr`), rent/sale, or `Private Office / Atelier`.\n"
            "2. **Property Details Lookup**: Ask about any listed property name to get its specs, area, and `₹/sqft`.\n"
            "3. **Karnataka SR Rates & Stamp Duty**: Statutory rates across 31 districts.\n"
            "4. **NRI / Foreign Buyer Compliance**: FEMA, NRE/NRO repatriation, and Consular POA.\n"
            "5. **Owner Listing & Viewings**: Guidance on registering properties, 4K tours, pricing plans, and service tickets.",
            [
                {"label": "🏰 Explore Properties", "action": "navigate", "url": "/properties.html"},
                {"label": "🏠 Owner Portal", "action": "navigate", "url": "/owner-profile"},
            ],
        )

    if re.fullmatch(r"(thanks|thank you|thx|great|awesome|ok|okay|bye|goodbye)[!.\s]*", msg_l):
        return build(
            "You are most welcome. I remain at your disposal whenever you wish to explore properties, valuations, or NRI compliance.",
            [
                {"label": "🏰 Explore Estates", "action": "navigate", "url": "/properties.html"},
                {"label": "💬 WhatsApp Concierge", "action": "whatsapp", "text": "Hello Prime Concierge"},
            ],
        )

    # 2. Direct Property Name / Project Lookup
    direct_prop = _find_direct_property_match(db, raw_msg)
    if direct_prop is not None:
        rep, acts = _build_direct_property_reply(direct_prop)
        return build(rep, acts)

    # 3. Extract current filters and merge conversation follow-up context if applicable
    filters = extract_property_filters(raw_msg)
    topic, topic_score = _score_knowledge_topic(raw_msg)

    # Strong domain intent (e.g. Karnataka SR guidance value, FEMA NRI compliance, add property, pricing) takes precedence
    if topic and topic_score >= 4:
        return build(topic["reply"], topic["actions"])

    # If message looks like a short follow-up ("any under 2 Cr?", "for rent?", "what about Mumbai?")
    if history and filters["is_property_search"] and not (filters["city_label"] or filters["state"] or filters["country_code"] or filters["pin_code"]):
        for turn in reversed(history):
            if turn.get("role") == "user" and turn.get("content"):
                prev = extract_property_filters(str(turn["content"]))
                if prev.get("city_label") or prev.get("state") or prev.get("country_code"):
                    if not filters["city_label"]:
                        filters["city_label"] = prev["city_label"]
                        filters["city_terms"] = prev["city_terms"]
                    if not filters["state"]:
                        filters["state"] = prev["state"]
                    if not filters["country_code"]:
                        filters["country_code"] = prev["country_code"]
                        filters["country_name"] = prev["country_name"]
                    if not filters["property_type"] and prev["property_type"]:
                        filters["property_type"] = prev["property_type"]
                    break

    # Prefer Knowledge Topic if strong non-search domain match (e.g. SR valuation, NRI FEMA, pricing, maintenance)
    has_specific_search_criteria = any([
        filters["pin_code"],
        filters["city_label"],
        filters["state"],
        filters["bedrooms"] is not None,
        filters["min_price"] is not None,
        filters["max_price"] is not None,
        filters["listing_type"] is not None,
        filters["property_type"] is not None,
    ])
    if topic and not has_specific_search_criteria:
        return build(topic["reply"], topic["actions"])

    if filters["is_property_search"] and has_specific_search_criteria:
        rep, acts = _run_property_search(db, filters)
        return build(rep, acts)

    if topic:
        return build(topic["reply"], topic["actions"])

    if filters["is_property_search"]:
        rep, acts = _run_property_search(db, filters)
        return build(rep, acts)

    # 4. Helpful fallback with actionable suggestions
    return build(
        "I would be glad to help with that! You can ask me about:\n"
        "• **Properties by Location, Budget or Type** (e.g., *\"2 BHK in Bengaluru under 2 Cr\"*, *\"Private Office in Whitefield\"*, *\"PIN 560066\"*)\n"
        "• **Karnataka SR Guidance Value & Stamp Duty**\n"
        "• **NRI / Foreign Buyer FEMA Rules & Consular POA**\n"
        "• **Listing a Property, Viewings, 4K Tours, or Pricing Plans**",
        [
            {"label": "🏰 Explore Properties", "action": "navigate", "url": "/properties.html"},
            {"label": "🏛️ SR Calculator", "action": "navigate", "url": "/investment-dashboard#sr-valuation-tool"},
            {"label": "🌍 Foreign Buyer Guide", "action": "navigate", "url": "/foreign-investors"},
            {"label": "💬 WhatsApp Desk", "action": "whatsapp", "text": f"Hello Prime Concierge: {raw_msg}"},
        ],
    )
