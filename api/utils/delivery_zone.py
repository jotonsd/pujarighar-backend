"""Inside / outside Dhaka from an address — the same rule and lists as the
storefront's frontend/src/utils/deliveryZone.ts (keep them in step).

Inside = Dhaka city only. Savar, Keraniganj, Dhamrai, Dohar and Nawabganj
are in Dhaka district but charged as outside; every other district is outside.
"""
import re
import unicodedata

DHAKA = (
    "dhaka", "ঢাকা",
)

OTHER_DISTRICTS = (
    "bagerhat", "বাগেরহাট", "bandarban", "বান্দরবান", "barguna", "বরগুনা", "barishal", "barisal", "বরিশাল",
    "bhola", "ভোলা", "bogura", "bogra", "বগুড়া", "brahmanbaria", "ব্রাহ্মণবাড়িয়া", "chandpur", "চাঁদপুর",
    "chapainawabganj", "chapai nawabganj", "চাঁপাইনবাবগঞ্জ", "chattogram", "chittagong", "ctg", "চট্টগ্রাম",
    "chuadanga", "চুয়াডাঙ্গা", "cox's bazar", "coxs bazar", "coxsbazar", "cox bazar", "কক্সবাজার",
    "cumilla", "comilla", "কুমিল্লা", "dinajpur", "দিনাজপুর", "faridpur", "ফরিদপুর", "feni", "ফেনী",
    "gaibandha", "গাইবান্ধা", "gazipur", "গাজীপুর", "gopalganj", "গোপালগঞ্জ", "habiganj", "হবিগঞ্জ",
    "jamalpur", "জামালপুর", "jashore", "jessore", "যশোর", "jhalokati", "jhalakathi", "ঝালকাঠি", "jhenaidah",
    "ঝিনাইদহ", "joypurhat", "জয়পুরহাট", "khagrachhari", "khagrachari", "খাগড়াছড়ি", "khulna", "খুলনা",
    "kishoreganj", "কিশোরগঞ্জ", "kurigram", "কুড়িগ্রাম", "kushtia", "কুষ্টিয়া", "lakshmipur", "laxmipur",
    "লক্ষ্মীপুর", "lalmonirhat", "লালমনিরহাট", "madaripur", "মাদারীপুর", "magura", "মাগুরা", "manikganj",
    "মানিকগঞ্জ", "meherpur", "মেহেরপুর", "moulvibazar", "maulvibazar", "মৌলভীবাজার", "munshiganj",
    "মুন্সিগঞ্জ", "mymensingh", "ময়মনসিংহ", "naogaon", "নওগাঁ", "narail", "নড়াইল", "narayanganj",
    "narayangonj", "narayangang", "narayngonj", "nganj", "নারায়ণগঞ্জ", "নারায়নগঞ্জ", "নারায়ণগঞ্জ",
    "narsingdi", "নরসিংদী", "natore", "নাটোর", "netrokona", "নেত্রকোনা", "nilphamari", "নীলফামারী",
    "noakhali", "নোয়াখালী", "pabna", "পাবনা", "panchagarh", "পঞ্চগড়", "patuakhali", "পটুয়াখালী",
    "pirojpur", "পিরোজপুর", "rajbari", "রাজবাড়ী", "rajshahi", "রাজশাহী", "rangamati", "রাঙ্গামাটি",
    "রাঙামাটি", "rangpur", "রংপুর", "satkhira", "সাতক্ষীরা", "shariatpur", "শরীয়তপুর", "sherpur", "শেরপুর",
    "sirajganj", "সিরাজগঞ্জ", "sunamganj", "সুনামগঞ্জ", "sylhet", "সিলেট", "tangail", "টাঙ্গাইল",
    "thakurgaon", "ঠাকুরগাঁও",
)

DHAKA_AREAS = (
    "mirpur", "মিরপুর", "uttara", "উত্তরা", "dhanmondi", "ধানমন্ডি", "gulshan", "গুলশান", "banani", "বনানী",
    "mohammadpur", "মোহাম্মদপুর", "motijheel", "মতিঝিল", "badda", "বাড্ডা", "rampura", "রামপুরা", "khilgaon",
    "খিলগাঁও", "jatrabari", "যাত্রাবাড়ী", "demra", "ডেমরা", "shyamoli", "শ্যামলী", "farmgate", "ফার্মগেট",
    "tejgaon", "তেজগাঁও", "malibagh", "মালিবাগ", "mogbazar", "moghbazar", "মগবাজার", "shantinagar",
    "শান্তিনগর", "lalbagh", "লালবাগ", "kamrangirchar", "কামরাঙ্গীরচর", "hazaribagh", "হাজারীবাগ", "pallabi",
    "পল্লবী", "kafrul", "কাফরুল", "mohakhali", "মহাখালী", "bashundhara", "বসুন্ধরা", "baridhara", "বারিধারা",
    "khilkhet", "খিলক্ষেত", "dakshinkhan", "দক্ষিণখান", "uttarkhan", "উত্তরখান", "wari", "ওয়ারী",
    "sutrapur", "সূত্রাপুর", "gendaria", "গেন্ডারিয়া", "shahbagh", "শাহবাগ", "ramna", "রমনা", "paltan",
    "পল্টন", "kalabagan", "কলাবাগান", "azimpur", "আজিমপুর", "adabor", "আদাবর", "agargaon", "আগারগাঁও",
    "karwan bazar", "kawran bazar", "কারওয়ান বাজার", "sabujbagh", "সবুজবাগ", "basabo", "বাসাবো", "mugda",
    "মুগদা", "shyampur", "শ্যামপুর", "kadamtali", "কদমতলী", "chawkbazar", "চকবাজার", "bangshal", "বংশাল",
    "puran dhaka", "পুরান ঢাকা", "old dhaka", "cantonment", "ক্যান্টনমেন্ট", "mirpur dohs", "banasree",
    "বনশ্রী", "aftabnagar", "আফতাবনগর",
)

OUTSIDE_IN_DHAKA = (
    "dohar", "দোহার", "nawabganj", "নবাবগঞ্জ",
    "keraniganj", "কেরানীগঞ্জ", "কেরাণীগঞ্জ", "zinzira", "jinjira", "জিনজিরা", "dhamrai", "ধামরাই",
    "savar", "সাভার", "ashulia", "আশুলিয়া", "hemayetpur", "হেমায়েতপুর",
)



def _norm(s: str) -> str:
    s = unicodedata.normalize('NFC', s or '').lower().replace('\u2019', "'").replace('`', "'")
    return re.sub(r'\s+', ' ', s).strip()


_EDGE = re.compile(r'[\s,.;:\-/()|।]')


def _has_word(text: str, word: str) -> bool:
    start = 0
    while True:
        i = text.find(word, start)
        if i < 0:
            return False
        before = text[i - 1] if i else ''
        after = text[i + len(word)] if i + len(word) < len(text) else ''
        if (not before or _EDGE.match(before)) and (not after or _EDGE.match(after)):
            return True
        start = i + 1


_D, _O, _A, _X = ([_norm(w) for w in lst] for lst in (DHAKA, OTHER_DISTRICTS, DHAKA_AREAS, OUTSIDE_IN_DHAKA))


def detect_zone(district: str = '', *address_parts: str) -> str | None:
    """'inside' / 'outside', or None if the address gives no clue."""
    d = _norm(district)
    everything = _norm(', '.join(p for p in (district, *address_parts) if p))
    if any(_has_word(everything, w) for w in _X):
        return 'outside'
    if d:
        if any(_has_word(d, w) for w in _D):
            return 'inside'
        if any(_has_word(d, w) for w in _O):
            return 'outside'
    text = _norm(', '.join(p for p in address_parts if p))
    if not text:
        return None
    if any(_has_word(text, w) for w in _O):
        return 'outside'
    if any(_has_word(text, w) for w in _D) or any(_has_word(text, w) for w in _A):
        return 'inside'
    return None


def zone_of(district: str = '', *address_parts: str) -> str:
    """Always an answer: unclear addresses count as outside (only Dhaka city is inside)."""
    return detect_zone(district, *address_parts) or 'outside'
