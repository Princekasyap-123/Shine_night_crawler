"""
City slices for the search rotation.

Shine shows at most ~45 pages for any one search, so an unfiltered
search for a term only ever reaches the same top slice of candidates,
night after night. Adding a "Current Location" filter splits each term
into many smaller searches, each with its own ~45 pages, so candidates
past the cap of the unfiltered search become reachable.

Cities are crawled top tier first: metros have the most candidates, so
they are worth the night's first hours. The values are Shine's own
option values from the advanced-search form's `Loc_DropDownList`
(the checkbox `input[name="selectItemLoc_DropDownList"][value=...]`).
"""

# (label, Shine location value), in crawl order within each tier.
TIER_1 = (
    ("Delhi", "406"),
    ("Mumbai City", "437"),
    ("Bangalore", "243"),
    ("Hyderabad", "246"),
    ("Chennai", "244"),
    ("Kolkata", "247"),
    ("Pune", "249"),
    ("Gurugram", "423"),
    ("Noida", "453"),
    ("Ahmedabad", "285"),
    ("Navi Mumbai", "522"),
    ("Thane", "523"),
    ("Ghaziabad", "454"),
    ("Faridabad", "424"),
)

TIER_2 = (
    ("Jaipur", "353"),
    ("Lucknow", "378"),
    ("Chandigarh", "404"),
    ("Indore", "321"),
    ("Kochi", "310"),
    ("Coimbatore", "361"),
    ("Nagpur", "329"),
    ("Surat", "290"),
    ("Vadodara", "291"),
    ("Bhopal", "319"),
    ("Bhubaneswar", "341"),
    ("Vishakhapatnam", "258"),
    ("Patna", "272"),
    ("Ludhiana", "349"),
    ("Kanpur", "377"),
    ("Nashik", "330"),
    ("Mohali", "442"),
    ("Dehradun", "386"),
    ("Rajkot", "289"),
    ("Guwahati", "263"),
    ("Ranchi", "305"),
    ("Raipur", "278"),
    ("Mysore", "308"),
    ("Madurai", "364"),
    ("Vijayawada", "400"),
    ("Thiruvanananthapuram", "315"),
    ("Mangalore", "307"),
    ("Agra", "371"),
    ("Varanasi", "385"),
    ("Meerut", "380"),
    ("Aurangabad", "326"),
    ("Jodhpur", "355"),
    ("Amritsar", "347"),
    ("Jalandhar", "348"),
)

TIER_3 = (
    ("Udaipur", "358"),
    ("Kota", "356"),
    ("Ajmer", "351"),
    ("Allahabad", "373"),
    ("Gorakhpur", "375"),
    ("Bareilly", "374"),
    ("Aligarh", "372"),
    ("Moradabad", "381"),
    ("Haridwar", "519"),
    ("Gwalior", "320"),
    ("Jabalpur", "322"),
    ("Ujjain", "324"),
    ("Jamshedpur", "303"),
    ("Dhanbad", "301"),
    ("Bokaro", "300"),
    ("Cuttack", "342"),
    ("Rourkela", "441"),
    ("Siliguri", "397"),
    ("Durgapur", "395"),
    ("Asansol", "393"),
    ("Jammu", "297"),
    ("Srinagar", "299"),
    ("Shimla", "296"),
    ("Panipat", "293"),
    ("Karnal", "421"),
    ("Hisar", "420"),
    ("Rohtak", "425"),
    ("Sonipat", "478"),
    ("Patiala", "445"),
    ("Bathinda", "444"),
    ("Salem", "366"),
    ("Tiruchirappalli", "367"),
    ("Erode", "362"),
    ("Tiruppur", "7707"),
    ("Vellore", "368"),
    ("Hubli", "429"),
    ("Belgaum", "306"),
    ("Thrissur", "316"),
    ("Kozhikode", "312"),
    ("Guntur", "254"),
    ("Nellore", "256"),
    ("Tirupati", "399"),
    ("Warangal", "260"),
    ("Kolhapur", "328"),
    ("Solapur", "332"),
    ("Jalgaon", "327"),
    ("Bhavnagar", "415"),
    ("Jamnagar", "287"),
    ("Gandhinagar", "286"),
    ("Vapi", "410"),
    ("Panaji", "284"),
)

TIERS = (TIER_1, TIER_2, TIER_3)

LOCATION_VALUES = {label: value for tier in TIERS for label, value in tier}

_SLICE_SEPARATOR = " @ "


def slice_label(term: str, location: str | None) -> str:
    """
    The name one (term, city) search goes by: stored as the candidate's
    search_term (so the dashboard's per-term stats split by city) and
    used as the key for the done/cooldown/attempt bookkeeping.
    """
    return f"{term}{_SLICE_SEPARATOR}{location}" if location else term
