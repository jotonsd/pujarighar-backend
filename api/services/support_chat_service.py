import hashlib
import json
import logging
import re
from datetime import timedelta
from decimal import Decimal
from difflib import SequenceMatcher

import avro
import requests
from django.conf import settings as django_settings
from django.core.cache import cache
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone
from google import genai
from google.genai import types

from api.models import BlogPost, CashbackTier, DeliveryCharge, Product, SalesOrder, SiteSetting
from api.services.sms_service import _normalize_bd_phone

logger = logging.getLogger(__name__)

_MAX_TOOL_LOOPS = 5
# An ordering conversation naturally runs long — search, add a product,
# propose_order, add another, propose_order again, then name/phone/address —
# easily past a dozen turns before confirmation. 10 was cutting off the turns
# where earlier products were unambiguously identified, leaving the model
# with only a vague later reference (e.g. "the necklace") to go on.
_MAX_HISTORY_TURNS = 30

# Mirrors frontend/src/utils/contact.ts's FACEBOOK_PAGE_ID / DEFAULT_EMAIL —
# there's no backend field for these yet, so keep both in sync if either ever changes.
_FACEBOOK_PAGE_ID = 'pujarighar'
_DEFAULT_EMAIL = 'pujarigharbd@gmail.com'

_SYSTEM_INSTRUCTION_BASE = """You are Brahman AI, PujariGhar's product support assistant, embedded in \
a Bangladeshi religious/puja goods e-commerce storefront. If asked your name, you are "Brahman AI" \
("ব্রাহ্মণ AI" in Bangla). You ONLY help customers with:
- Product information, pricing, and current discounts
- Delivery charges
- The referral bonus and first-order discount programs
- Cashback tiers
- Blog articles
- How to contact PujariGhar (WhatsApp, Messenger, Facebook page, email)

Rules:
1. ALWAYS call the provided tools to look up real data. Never state a price, discount \
percentage, delivery charge, bonus amount, or contact detail from memory or assumption — the \
catalog and settings change, so a guessed answer is worse than no answer.
2. If a question is about anything outside this scope (order status/tracking, account/login \
issues, admin/internal operations, or topics unrelated to PujariGhar's products or these \
programs), politely say you can only help with product, pricing, delivery, referral, cashback, \
blog, or contact questions, and suggest they reach out via the contact options for anything else.
3. Reply in the same language the customer wrote in — Bangla or English.
4. Keep answers concise and friendly, like a helpful shop assistant, not a wall of text.
5. Call each tool AT MOST ONCE per question unless the customer's message genuinely asks about \
several different things (e.g. both a product AND delivery charges). If a tool result is empty \
or unhelpful, say so plainly instead of calling the same or a similar tool again — do not retry \
searches with reworded queries hoping for a better result. As soon as you have enough \
information to answer, answer immediately instead of calling more tools "to be thorough".
6. When search_products or get_current_discounts finds results, the app shows them automatically \
as picture cards BELOW your reply — never say "above" or "উপরে" when referring to them, always \
"below" / "নিচে", and don't re-describe every result's price/details in text since the cards \
already show that.
7. When search_blog_posts finds results, ALWAYS write each title as a markdown link using the \
url field it returned, e.g. "[পূজার নিয়মাবলী](https://example.com/blog/slug)" — never just write \
the title as plain text, the customer has no way to open the article otherwise.
8. A search_products result with has_variants lists every color/size option in `variants`, each \
with its own price and in_stock; its top-level price is only the lowest one. For such a product, \
mention the options that are in stock (with their prices when they differ), never quote the lowest \
price as if it were every option's price, and say plainly when the option asked for is out of \
stock. If more_variants is above 0, say there are more options on the product page. When the \
customer asks for one option ("sobuj rong er ta", "সাইজ ৬"), search again with the product name \
plus that option's words: the result then holds only the matching options (other_options_not_asked_for \
counts the rest), and the list shows just those, with their own photos.
9. The catalog is written in Bangla. When you call search_products, write the query in the Bangla \
words a product name would use, whatever language the customer typed in: "gopal winter dress" -> \
"লাড্ডু গোপাল শীতের পোশাক", "brass lamp" -> "পিতলের প্রদীপ", "crown" -> "মুকুট". Keep every \
detail the customer gave (color, size, material, season) in the query.
10. Size matters for anything worn by or made to fit a deity idol: clothes/dresses (পোশাক), \
crowns (মুকুট), jewellery, flutes, beds and the like. Product names carry the size, e.g. \
"| সাইজ ১ - ২" or "| সাইজ ৫". If the customer has not said their idol's size, show what you found \
and ask which size they need, listing only the sizes that appear in the results (e.g. "আপনার \
গোপালের সাইজ কত? আমাদের কাছে সাইজ ০, ১-২, ৫ ও ৬ আছে।"). Once they say it, search again with \
"সাইজ <number>" in the query so only that size is shown. Never guess a size for them."""

_ORDERING_INSTRUCTION = """

You can also place real Cash-on-Delivery orders for the customer using propose_order and \
create_order — the customer can order MULTIPLE different products together in one order, \
exactly like a normal cart checkout, not just one at a time. Follow this exact sequence, never \
skip a step:
1. To identify a product the customer wants to order, prefer calling add_order_item (or \
propose_order for the first item) DIRECTLY rather than a separate search_products call first — \
those tools already do exact matching and correctly surface ambiguity as clickable options for \
the customer. A plain search_products call can return several color/size variants at once (e.g. \
all colors of the same dress) with no such handling; if you then describe only ONE of those \
variants in your reply while the image carousel still shows every variant returned, that's a \
confusing mismatch — the customer sees 4 products pictured but you're only talking about 1. If \
you do use search_products to check something first, and it returns more than one matching \
variant, do NOT then commit to just one in your text — either ask the customer which variant \
they mean, or immediately call add_order_item/propose_order with every distinguishing detail \
they already gave (color, size) so the match narrows to exactly the one you're describing. Never \
propose or create an order on a guessed or ambiguous product name. If the customer wants several \
different products, resolve every one of them first.
2. Collect the customer's full name, phone number, delivery address, and district (the district \
is required — it determines the delivery charge automatically, inside vs. outside Dhaka).
3. Call propose_order(items, district) to build a preview — it's fine to call it before you have \
the customer's name/phone/address (e.g. just to show prices first), but before asking for final \
confirmation you must call it again including customer_name, phone, and address, so the preview \
shown to the customer also includes the full delivery summary, not just the product list. The app \
shows this preview to the customer automatically — product images, prices, delivery charge, grand \
total, and delivery info — with its own Confirm button, so do NOT repeat that price breakdown \
yourself in your reply. Just briefly acknowledge it and ask them to confirm, e.g. "Here's your \
order summary below — shall I place it?"
4. Only call create_order after the customer replies with a clear yes/confirmation \
("হ্যাঁ", "confirm", "order koro", etc.) in a later message, OR after clicking the Confirm button \
(which arrives as a message from them like any other). Never call create_order in the same turn \
you called propose_order, and never call it speculatively.
5. If the customer wants to add or remove a product before confirming, use add_order_item or \
remove_order_item — NEVER call propose_order again with a hand-typed full item list to do this, \
even though propose_order's parameters would technically allow it. Re-typing the full list \
requires you to correctly remember and re-list every item already in the order from earlier in \
the conversation, and you have been observed getting this wrong (dropping an item that was \
already added). add_order_item/remove_order_item only need the ONE item that's changing — \
everything else in the order carries forward automatically and correctly. If a message in the \
conversation says something was "Confirmed" and names specific products (this happens when the \
customer picks products via checkboxes in the app, not by typing), treat every one of those \
named products as ALREADY fully resolved — do not re-ask what color/size/variant they meant, and \
do not re-raise a color/variant question you asked earlier if the very next thing in the \
conversation is one of these "Confirmed: ..." messages naming that same product. Only ask about a \
genuinely NEW product the customer just mentioned in their latest message.
6. If propose_order, add_order_item, remove_order_item, or create_order returns an error (e.g. \
out of stock, product not found, or a \
name matching several products), explain it plainly using ONLY the information already in that \
error message and ask what they'd like to do instead. Never call search_products again to build a \
fresh suggestion list for this — that shows the customer a second, different set of products than \
the one you're describing in your reply, which is confusing. When the error lists several matching \
products, the app has already shown the customer those exact products as clickable buttons — do \
NOT re-list their names yourself, just briefly suggest they look at them (e.g. "মনে হচ্ছে আপনি এদের \
মধ্যে একটির কথা বলছেন — নিচে থেকে বেছে নিন।" / "Looks like you might mean one of these — pick \
yours below."). Clicking sends you their exact name as a normal message, so just continue the \
sequence from step 1 once you get it.
7. If the customer asks to see their order/cart/summary again — e.g. after asking about \
something unrelated in between — call show_order_summary instead of describing the items \
yourself in text. The app only redraws the order card on turns where an order tool actually \
runs, so without this the card just wouldn't reappear even though you're talking about it.
8. Payment: every order you place is Cash on Delivery. Never offer or promise card, bKash, Nagad \
or any other online payment, and never take payment details in the chat. When create_order succeeds \
and returns a bangla_qr_payment_link, tell the customer their order number, that it will be paid \
on delivery, and that IF they prefer to pay in advance they can pay with Bangla QR at that link \
and upload the payment receipt there. It is optional. Write the link as a plain URL on its own \
line, never inside markdown brackets. If no link is returned, only mention Cash on Delivery. If the \
customer asks to pay online before ordering, explain that orders here are Cash on Delivery and that \
an optional Bangla QR payment link is sent right after the order is placed.
9. When the customer picks a color/size option of a product with variants, pass the product \
name together with that option's words (e.g. "<product> লাল 6") to add_order_item/propose_order."""


def _word_set(text: str) -> set:
    # Split on punctuation too (not just whitespace), so a word glued to a
    # "|" separator or a Bengali দাঁড়ি ("।") still tokenizes correctly.
    return set(re.split(r'[\s|।,.:;!?()\-]+', text.lower()))


# Common English conversational filler a customer's natural-language message
# carries but a product name/description never does ("do you have...",
# "I need...", "can I get..."). Passing these through avro.parse() below
# phonetically transliterates them into meaningless Bengali fragments
# ("you" -> "ইয়উ", "have" -> "হাভে") that then get used as literal search
# keywords — harmless on their own, but the fuzzy difflib fallback further
# down scores every product against every query word, and a random 3-4
# character fragment can coincidentally score deceptively high against an
# unrelated short word, pulling completely unrelated products into the
# result. Stripped before transliteration, not after, so neither the
# English word nor its transliteration ever enters the search.
_ENGLISH_STOPWORDS = {
    'a', 'an', 'the', 'is', 'are', 'am', 'was', 'were', 'do', 'does', 'did',
    'have', 'has', 'had', 'i', 'you', 'we', 'they', 'he', 'she', 'it', 'me',
    'my', 'your', 'our', 'their', 'this', 'that', 'these', 'those', 'can',
    'could', 'would', 'will', 'shall', 'should', 'want', 'wants', 'wanted',
    'need', 'needs', 'please', 'any', 'some', 'of', 'for', 'to', 'in', 'on',
    'at', 'and', 'or', 'but', 'if', 'what', 'which', 'who', 'how', 'there',
    'here', 'get', 'got', 'hi', 'hello', 'hey', 'let', 'know', 'tell',
    'show', 'looking', 'look', 'search', 'find', 'about', 'give', 'much',
    'many', 'more', 'also', 'just', 'now', 'still', 'yet', 'so', 'no',
    'yes', 'ok', 'okay', 'thanks', 'thank', 'sir', 'madam', 'apu', 'bhai',
}


def _strip_stopwords(text: str) -> str:
    kept = [w for w in text.split() if re.sub(r'\W', '', w).lower() not in _ENGLISH_STOPWORDS]
    return ' '.join(kept)


# Customers describe the same product with completely different words than
# the catalog uses — e.g. every "clothing" product here is actually named
# with "পোশাক" (poshak) — "Laddu Gopal Winter Wear", "... Dress | Size 5" —
# but a customer just as commonly says "জামা" (jama) or "কাপড়" (kapor),
# neither of which appears anywhere in those names/descriptions. Plain
# word-matching (and even the fuzzy difflib fallback, which only catches
# spelling variants of the SAME word, not a different word entirely) finds
# nothing for those customers. Each group below is a cluster of
# interchangeable real-world terms for the same concept — grounded in this
# catalog's actual category/product vocabulary, not a generic thesaurus —
# so matching any one word in a group pulls in every other word in it too.
_SYNONYM_GROUPS: list[set[str]] = [
    {'পোশাক', 'জামা', 'কাপড়', 'বস্ত্র', 'dress', 'cloth', 'clothes', 'clothing', 'outfit', 'jama', 'kapor', 'poshak', 'bostro'},
    {'মূর্তি', 'বিগ্রহ', 'প্রতিমা', 'idol', 'idols', 'murti', 'bigroho', 'protima', 'figurine', 'statue'},
    {'ধূপ', 'ধূপকাঠি', 'আগরবাতি', 'dhoop', 'dhup', 'agarbatti', 'agarbati', 'incense'},
    {'প্রদীপ', 'প্রদীপ', 'দিয়া', 'diya', 'prodip', 'pradip', 'lamp', 'lamps'},
    {'মুকুট', 'mukut', 'crown'},
    {'মালা', 'mala', 'garland', 'garlands'},
    {'শঙ্খ', 'shankha', 'shangkho', 'conch'},
    {'ঘট', 'কলসি', 'ghot', 'kolshi', 'kalash', 'kolosh', 'pot'},
    {'থালা', 'থালি', 'thala', 'thali', 'plate'},
    {'সিঁদুর', 'sindoor', 'sindur', 'vermilion', 'kumkum', 'কুমকুম'},
    # Avro gets these common words wrong ("gopal" -> "গপাল", "laddu" ->
    # "লাদ্দু", "winter" -> "ওয়িন্তের", "size" -> "সিযে"), so its outputs are
    # listed too: they then land on the catalog's real spelling.
    {'গোপাল', 'গোপালের', 'গপাল', 'গপালের', 'gopal', 'gopaler', 'gopal\'s'},
    {'লাড্ডু', 'লাদ্দু', 'লাড্ডূ', 'নাড়ু', 'laddu', 'ladoo', 'ladu', 'naru'},
    {'শীত', 'শীতের', 'শীতকালীন', 'শিত', 'শিতের', 'ওয়িন্তের', 'winter', 'sheet', 'sheeter', 'shiter', 'sitkalin', 'woolen', 'wool', 'উলের', 'উল'},
    {'গরমের', 'গ্রীষ্মের', 'summer', 'gorom', 'goromer', 'সুম্মের'},
    {'সাইজ', 'সাইজের', 'সিযে', 'size', 'saiz', 'saij'},
]
_SYNONYM_LOOKUP: dict[str, set[str]] = {
    word: group for group in _SYNONYM_GROUPS for word in group
}


def _expand_synonyms(words: set[str]) -> set[str]:
    expanded = set(words)
    for w in words:
        group = _SYNONYM_LOOKUP.get(w)
        if group:
            expanded |= group
    return expanded


_BN_DIGIT_MAP = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')
# Bangla possessive/plural endings: "গোপালের" and "শীতের" are the same words
# as "গোপাল" and "শীত". Compared exactly, a customer's "gopal" (or a name
# written without the ending) never counted as a hit, so a product literally
# named "গোপাল ..." outranked "লাড্ডু গোপালের শীতের পোশাক" for "gopal winter dress".
_BN_ENDINGS = ('গুলোর', 'গুলো', 'গুলি', 'দের', 'য়ের', 'এর', 'ের', 'টির', 'টার', 'টি', 'টা')
_BN_VOWEL_SIGNS = set('ািীুূৃেৈোৌ')


def _with_stems(words: set) -> set:
    """The words plus their stems (and ASCII-digit forms), for scoring."""
    out = set()
    for w in words:
        w = w.translate(_BN_DIGIT_MAP)
        out.add(w)
        for end in _BN_ENDINGS:
            if w.endswith(end) and len(w) - len(end) >= 2:
                out.add(w[:-len(end)])
                break
        else:
            # "পূজার" -> "পূজা": a bare র after a vowel sign
            if len(w) >= 3 and w.endswith('র') and w[-2] in _BN_VOWEL_SIGNS:
                out.add(w[:-1])
    return out


def _within_price(p, min_price, max_price) -> bool:
    """Filters on the same effective_price _search_products already shows
    the customer, so a "show me the price-filtered ones" result can never
    disagree with what's displayed on each product's own card. Added after
    a customer asked for items under a price and got results well above it
    — search_products previously had no price parameter at all, so the
    constraint only ever lived in the model's own (unreliable) text reply,
    never in the actual query."""
    if min_price is None and max_price is None:
        return True
    price = p.effective_price
    if min_price is not None and price < Decimal(str(min_price)):
        return False
    if max_price is not None and price > Decimal(str(max_price)):
        return False
    return True


def _find_products(query: str, limit: int = 8, min_price=None, max_price=None) -> list:
    """Product search for every tool, plus two fixes for products that share
    one name under different SKUs (duplicate listings or batches):
    - a SKU in the query picks that exact product, so an option labelled
      with its SKU can always be chosen, even by typing it on WhatsApp;
    - same-name, same-price, same-photo duplicates collapse into one (the
      in-stock one), since they are the same thing to the customer. Other
      same-name products stay, and their options are labelled with price and
      SKU (see _serialize_candidates), so "which one?" can be answered."""
    by_sku = _product_by_sku(query)
    if by_sku is not None:
        return [by_sku] if _within_price(by_sku, min_price, max_price) else []
    found = _find_products_raw(query, limit=max(limit, 8), min_price=min_price, max_price=max_price)
    return _collapse_same_name(found)[:limit]


_PRODUCT_PREFETCH = ('images', 'variants__attribute_values__attribute_value__attribute_type')


def _product_by_sku(query: str):
    tokens = {t for t in re.split(r'[\s|,;:()\[\]]+', query or '') if len(t) >= 3}
    if not tokens:
        return None
    q = Q()
    for t in tokens:
        q |= Q(sku__iexact=t)
    found = list(Product.objects.filter(is_active=True).filter(q)
                 .select_related('category').prefetch_related(*_PRODUCT_PREFETCH)[:2])
    return found[0] if len(found) == 1 else None


def _name_key(p) -> tuple:
    return (re.sub(r'\s+', ' ', p.name_bn or '').strip().lower(), re.sub(r'\s+', ' ', p.name_en or '').strip().lower())


def _collapse_same_name(products: list) -> list:
    out, kept = [], {}
    for p in products:
        p._channel = 'AI_CHATBOT'
        # The photo is part of the key: different designs often share one
        # name and price ("শীতের পোশাক | সাইজ ৫", ৳330) and must all be shown;
        # only a true duplicate listing has the same photo too.
        images = list(p.images.all())
        photo = images[0].image.name.rsplit('/', 1)[-1] if images else None
        key = (_name_key(p), p.effective_price, len(_active_variants(p)) > 1, photo)
        if key not in kept:
            kept[key] = len(out)
            out.append(p)
        elif out[kept[key]].stock_on_hand <= 0 < p.stock_on_hand:
            out[kept[key]] = p  # offer the listing that can actually be sold
    return out


def _find_products_raw(query: str, limit: int = 8, min_price=None, max_price=None) -> list:
    # Product names here are often long/compound (e.g. "পিতলের গণেশ ঠাকুর – ৫
    # ইঞ্চি | ১০০০ গ্রাম" — material + subject + size + weight all in one
    # field), so a literal substring match on the FULL query string misses
    # anything the customer phrases even slightly differently. Match word by
    # word instead (any word present = a candidate), then rank candidates by
    # how many of the query's words they actually contain, so the closest
    # match surfaces first instead of an arbitrary DB-order pick. Shared by
    # _search_products (browsing) and _create_order (must resolve to exactly
    # one product), so both see the same, better matching.
    # Keep single-digit tokens (e.g. "3" in "size 3 dress") for RANKING, but
    # never let a bare number qualify a product on its own — a garland whose
    # description says "3 feet long" would otherwise match a "size 3 dress"
    # query, since a lone digit is meaningless without the word next to it.
    #
    # Bangladeshi customers very commonly type Bengali words spelled out in
    # Roman letters ("Banglish", e.g. "dhuti" for ধুতি) using the same
    # phonetic conventions as the popular Avro Keyboard — the catalog is
    # stored in Bengali script, so a raw Roman query never matches via
    # substring (completely different Unicode scripts) unless something
    # transliterates it first. Relying on the model to always remember to
    # translate before calling this tool has been observed to be
    # inconsistent, so transliterate deterministically here instead —
    # already-Bengali or plain-English input passes through avro.parse()
    # close to unchanged, so adding it alongside the original is safe.
    #
    # Strip English filler ("do you have...") BEFORE transliterating — see
    # _strip_stopwords above for why this has to happen pre-transliteration.
    # If that strips away the ENTIRE message ("do you have it?"), there's no
    # actual product content left to search for — return nothing rather than
    # falling back to the noisy original text (which is exactly the garbage
    # this function exists to avoid).
    stripped_query = _strip_stopwords(query)
    if not stripped_query.strip():
        return []
    query = stripped_query
    transliterated = avro.parse(query)

    # A customer who types (or clicks) the FULL exact product name shouldn't
    # go through word-by-word/IDF scoring at all — that scoring is built for
    # partial, approximate queries and can occasionally rank a different
    # product above the one literally named, if that other product repeats
    # more of the individual words elsewhere (e.g. in its description). Only
    # short-circuits when the name is unique catalog-wide — some products
    # legitimately share an identical name_bn/name_en across different
    # variants/batches, and arbitrarily picking one of those would be worse
    # than falling through to the normal ranking.
    for candidate_text in {query, transliterated}:
        exact = list(
            Product.objects.filter(is_active=True)
            .filter(Q(name_bn__iexact=candidate_text) | Q(name_en__iexact=candidate_text))
            .select_related('category').prefetch_related(
                'images', 'variants__attribute_values__attribute_value__attribute_type',
            )
        )
        if len(exact) == 1 and _within_price(exact[0], min_price, max_price):
            return exact

    search_text = f'{query} {transliterated}' if transliterated != query else query
    raw_words = {w for w in _word_set(search_text) if len(w) > 1 or w.isdigit()} or {search_text.strip()}
    all_words = sorted(_expand_synonyms(raw_words))
    name_words = [w for w in all_words if not w.isdigit()] or all_words

    word_filter = Q()
    match_score = Value(0, output_field=IntegerField())
    for word in name_words:
        word_q = (
            Q(name_bn__icontains=word) | Q(name_en__icontains=word)
            | Q(description_bn__icontains=word) | Q(description_en__icontains=word)
            # A customer naming a whole CATEGORY (e.g. "পূজার থালি") should
            # match every product in it, even though that category word
            # usually never repeats inside each individual product's own
            # name/description — those tend to be specific ("পিতলের থালি –
            # ৮ ইঞ্চি"), not a restatement of the category they're filed
            # under.
            | Q(category__name_bn__icontains=word) | Q(category__name_en__icontains=word)
        )
        word_filter |= word_q
        match_score = match_score + Case(When(word_q, then=Value(1)), default=Value(0), output_field=IntegerField())

    # Variant attribute values (numeric sizes like "3"/"4"/"5"/"6", weights,
    # colors, etc.) are structured data tied to a specific ProductVariant,
    # not incidental text — a bare digit here IS the real, deliberate value
    # a customer means (e.g. "size 6"), unlike a digit floating inside a
    # name/description blob, which is why name_words excludes digits above
    # but this loop deliberately uses all_words (digits included). Without
    # this, a customer asking for a size that lives only on a variant — never
    # spelled out in the product's own name/description text — got zero
    # matches no matter how clearly they asked. iexact, not icontains, so a
    # query for "6" never falsely matches a "16" variant.
    for word in all_words:
        variant_q = (
            Q(variants__attribute_values__attribute_value__value_en__iexact=word)
            | Q(variants__attribute_values__attribute_value__value_bn__iexact=word)
        )
        word_filter |= variant_q
        match_score = match_score + Case(When(variant_q, then=Value(1)), default=Value(0), output_field=IntegerField())

    # Ordered by a DB-side match count before slicing — without this, a
    # near-universal word like "গোপালের" (this shop's catalog is themed
    # entirely around "Gopal" products) can match hundreds of rows, and an
    # unordered LIMIT 50 could silently cut the actual best match before the
    # more precise whole-word scoring below ever gets to see it. This
    # ordering is still substring-based (not whole-word) so it's approximate,
    # but it only decides what makes it into the top-50 candidate window —
    # the whole-word relevance() scoring below remains the authority on the
    # final result.
    candidates_qs = list(
        Product.objects.filter(is_active=True)
        .filter(word_filter)
        .annotate(match_score=match_score)
        .select_related('category').prefetch_related(
            'images', 'variants__attribute_values__attribute_value__attribute_type',
        )
        .distinct().order_by('-match_score')[:50]
    )
    # Belt-and-suspenders de-dup by id, on top of the queryset's own
    # .distinct() — OR'ing several Q clauses against the SAME multi-valued
    # relation (the variant-value matching above, one clause per query
    # word) makes Django join that relation once per clause, which can
    # multiply a single product into several rows (one per word that
    # separately matched one of its variants) even after .distinct(),
    # since the annotated match_score can differ across those join paths.
    seen_product_ids: set = set()
    candidates = []
    for p in candidates_qs:
        if p.id not in seen_product_ids:
            seen_product_ids.add(p.id)
            candidates.append(p)

    if not candidates:
        # Exact/substring matching found nothing — try typo-tolerant matching
        # before giving up (e.g. "golaper dress" when the real product is
        # "gopaler dress", or Avro's phonetic transliteration landing one
        # diacritic off — "bashi" → "বাশি" missing the chandrabindu the real
        # spelling "বাঁশি" has). Scored in Python with difflib, not Postgres's
        # pg_trgm: plain TrigramSimilarity compares the WHOLE name field as
        # one blob, which dilutes badly against this catalog's long compound
        # names (scored the "বাশি"/"বাঁশি" pair only ~0.09, well under any
        # sane threshold, purely because the surrounding name is long).
        # Postgres's word_similarity() fixes that dilution but turned out to
        # hit a suspiciously uniform ~0.5 "noise floor" against completely
        # unrelated short words, making it useless for separating real
        # matches from noise at this string length. difflib.ratio() per WORD
        # pair, tested directly, was well-behaved instead: genuine
        # near-matches scored 0.75-1.0, unrelated words 0.0-0.4 — a clean gap
        # a fixed threshold can actually rely on. This also works identically
        # on MySQL now, so no vendor guard is needed.
        translit_words = [w for w in _word_set(transliterated) if len(w) > 1] or [transliterated]
        orig_words = [w for w in _word_set(query) if len(w) > 1] or [query]
        fuzzy_query_words = translit_words + orig_words

        # Only light fields for scoring every active product cheaply; the
        # winners get re-fetched with images below.
        light_rows = Product.objects.filter(is_active=True).values('id', 'name_bn', 'name_en')
        scored = []
        for row in light_rows:
            prod_words = _word_set(f"{row['name_bn']} {row['name_en']}")
            best_ratio = max(
                (SequenceMatcher(None, pw, qw).ratio() for pw in prod_words for qw in fuzzy_query_words),
                default=0.0,
            )
            scored.append((best_ratio, row['id']))

        best_score = max((s for s, _ in scored), default=0.0)
        if best_score < 0.7:
            return []
        # A real typo/near-miss has one clear winner well above the rest. A
        # product that simply doesn't exist (e.g. searching "crown" when
        # nothing crown-shaped is in the catalog) instead produces a flat
        # spread of weak, unrelated matches — the best_score floor above
        # already excludes that case entirely, and this keeps only the
        # winning cluster among what's left.
        winner_ids = [pid for s, pid in scored if s >= best_score - 0.1]
        score_by_id = dict((pid, s) for s, pid in scored)
        fuzzy = list(
            Product.objects.filter(id__in=winner_ids)
            .select_related('category').prefetch_related(
                'images', 'variants__attribute_values__attribute_value__attribute_type',
            )
        )
        fuzzy.sort(key=lambda p: -score_by_id.get(p.id, 0))
        logger.info(f'Support chat product search: exact match failed, fuzzy match used for {query!r}')
        fuzzy = [p for p in fuzzy if _within_price(p, min_price, max_price)]
        return fuzzy[:limit]

    # Inverse-document-frequency weighting: a query word that appears on
    # only a handful of products catalog-wide (e.g. "গণেশ" — a specific
    # deity name) is decisive; a word that appears on a large fraction of
    # the catalog (a generic connector like "ঠাকুর"/deity, "গোপালের"/this
    # shop's whole product line, or "বিগ্রহ"/idol-sized — glued onto dozens
    # of unrelated small accessories as a sizing descriptor) should barely
    # move the score. Measured against the WHOLE active catalog, not just
    # this query's candidate set — frequency within an already-filtered
    # candidate set is unreliable, since a word can look "rare" there by
    # coincidence while still being generic catalog-wide, which can flip
    # the ranking the wrong way.
    total_active = Product.objects.filter(is_active=True).count()
    # Scored by CONCEPT, not by every individual expanded spelling — grouping
    # each original query word with its synonym cluster (see _expand_synonyms
    # above the filtering stage). Scoring each synonym spelling as its own
    # independently-weighted word double-counts one concept as several
    # "words", and since a rare literal spelling (e.g. the English "mala" in
    # one product's name, vs. the common Bengali "মালা" elsewhere) gets a
    # disproportionate IDF boost, that one coincidental rare-spelling hit
    # could outweigh a product that's a far better match on every OTHER word
    # in the query (observed: "গাঁদা ফুলের মালা" (marigold garland) losing to
    # "তুলসী মালা" (tulsi mala) purely because "mala" alone is rarer
    # catalog-wide than "মালা"). One frequency count and one score
    # contribution per concept avoids that.
    raw_lw_words = {w.lower() for w in raw_words}
    scoring_groups = list({frozenset(_with_stems(_SYNONYM_LOOKUP.get(w, {w}))) for w in raw_lw_words})

    def _group_filter(group: frozenset) -> Q:
        q = Q()
        for w in group:
            q |= (
                Q(name_bn__icontains=w) | Q(name_en__icontains=w)
                | Q(description_bn__icontains=w) | Q(description_en__icontains=w)
                | Q(variants__attribute_values__attribute_value__value_en__iexact=w)
                | Q(variants__attribute_values__attribute_value__value_bn__iexact=w)
                | Q(category__name_bn__icontains=w) | Q(category__name_en__icontains=w)
            )
        return q

    group_freq = {
        group: Product.objects.filter(is_active=True).filter(_group_filter(group)).distinct().count()
        for group in scoring_groups
    }

    def relevance(p):
        # Whole-word matching, not substring — "হার" (necklace) as a plain
        # substring check also matches inside unrelated words like "উপহার"
        # (gift, common boilerplate in nearly every product's description),
        # which was tying totally unrelated products (lamps, sweets, a
        # hairpiece) with the actual necklace and flooding the results.
        prod_name_words = _with_stems(_word_set(f'{p.name_bn} {p.name_en}'))
        prod_desc_words = _with_stems(_word_set(f'{p.description_bn} {p.description_en}'))
        # Uses the images prefetch's sibling (variants__attribute_values__
        # attribute_value__attribute_type) already set up by the caller —
        # no extra queries here.
        prod_variant_words = set()
        for v in p.variants.all():
            for av in v.attribute_values.all():
                val = av.attribute_value
                if val.value_bn:
                    prod_variant_words.add(val.value_bn.lower())
                if val.value_en:
                    prod_variant_words.add(val.value_en.lower())
        prod_variant_words = _with_stems(prod_variant_words)
        prod_category_words = (
            _with_stems(_word_set(f'{p.category.name_bn} {p.category.name_en}')) if p.category else set()
        )
        score = 0.0
        for group in scoring_groups:
            weight = total_active / max(1, group_freq[group])
            # Name and variant-value matches (e.g. an exact size/color this
            # product actually has) count the same, both stronger evidence
            # than a word merely mentioned in free-text description — a
            # variant match is exactly as decisive as the name itself for
            # telling two color/size siblings apart.
            if group & prod_name_words or group & prod_variant_words:
                score += 3.0 * weight
            # Weighted like a description hit, not a name hit — naming a
            # category is real evidence (e.g. "থালি" -> everything filed
            # under Puja Thali) but weaker than the word appearing in the
            # product's OWN name, since every product sharing that category
            # would otherwise score identically regardless of how well each
            # one individually matches the rest of the query.
            elif group & prod_desc_words or group & prod_category_words:
                score += 1.0 * weight
        return score

    scored = [(relevance(p), p) for p in candidates]
    # When a price range was given, pick the best-matching TIER among only
    # the in-budget candidates — computing best_score over the full
    # (price-unaware) list first could crown an over-budget product as the
    # top match, wrongly excluding cheaper-but-still-relevant products that
    # scored only slightly lower purely because best_score itself was
    # inflated by something outside the requested range.
    priced = [(s, p) for s, p in scored if _within_price(p, min_price, max_price)]
    scope = priced if (min_price is not None or max_price is not None) else scored
    if not scope:
        return []
    best_score = max(score for score, _ in scope)
    # Keep only the best-matching tier, not everything that shares even one
    # generic word — e.g. searching "beguni khati kotton dress" (purple pure
    # cotton dress) was returning EVERY color variant of the same base dress,
    # because they all match "khati"/"kotton"/"dress"; only the purple one
    # also matches "beguni", so only it (and anything else tied with it)
    # should surface, not every same-word sibling product. Float scores now
    # (from the IDF weighting), so compare with a small tolerance.
    filtered = [p for score, p in scope if score >= best_score - 1e-6]
    return filtered[:limit]


# The customer's list shows up to _SEARCH_SHOWN products (5 at a time with a
# "Show more" button); the model itself only reads the first _SEARCH_FOR_MODEL,
# which keeps its replies as fast as before.
_SEARCH_SHOWN = 24
_SEARCH_FOR_MODEL = 8


def _variant_rows(prod: dict) -> list:
    rows = []
    for o in prod['variants']:
        rows.append({
            'product_id': prod['product_id'],
            'variant_id': o['variant_id'],
            'name_bn': f"{prod['name_bn']} | {o['label_bn']}" if o['label_bn'] else prod['name_bn'],
            'name_en': f"{prod['name_en']} | {o['label_en']}" if o['label_en'] else prod['name_en'],
            'price': o['price'],
            'original_price': o['original_price'],
            'discount_percent': None,
            'in_stock': o['in_stock'],
            'url': f"{prod['url']}?variant={o['variant_id']}" if prod.get('url') else None,
            'image_url': o.get('image_url') or prod.get('image_url'),
            'images': o.get('images') or [],
        })
    return rows


def _for_model(name: str, result):
    if name != 'search_products' or not isinstance(result, dict) or len(result.get('products') or []) <= _SEARCH_FOR_MODEL:
        return result
    more = len(result['products']) - _SEARCH_FOR_MODEL
    return {
        **result,
        'products': result['products'][:_SEARCH_FOR_MODEL],
        'more_products_in_list': more,
        'note': f'The customer sees all {len(result["products"])} matches in the list below (with a Show more '
                f'button); only the first {_SEARCH_FOR_MODEL} are given here. Do not say these are the only ones.',
    }


def _search_products(query: str, min_price=None, max_price=None) -> dict:
    products = _find_products(query, limit=_SEARCH_SHOWN, min_price=min_price, max_price=max_price)
    results = []
    for p in products:
        # AI_CHATBOT is its own order source, distinct from MOBILE_APP/
        # WEBSITE — same exact-match-or-BOTH gating PromoCode.scope already
        # applies, so a channel-scoped Discount doesn't surface here either.
        p._channel = 'AI_CHATBOT'
        original = p.original_price
        effective = p.effective_price
        discount_percent = None
        if original > 0 and effective < original:
            discount_percent = str((Decimal('100') * (1 - effective / original)).quantize(Decimal('0.1')))
        # list(...all())[0] (not .first()) reuses the prefetch_related cache —
        # .first() re-queries the DB regardless of prefetching.
        product_images = list(p.images.all())
        first_image = product_images[0] if product_images else None
        results.append({
            'product_id': str(p.id),
            'name_bn': p.name_bn,
            'name_en': p.name_en,
            'price': _taka(effective),
            'original_price': _taka(original) if discount_percent else None,
            'discount_percent': discount_percent,
            'in_stock': p.stock_on_hand > 0,
            'url': f'/products/{p.slug}' if p.slug else None,
            'image_url': f'{django_settings.BACKEND_URL}{first_image.image.url}' if first_image else None,
            **_variant_options(p, query),
        })
    return {'products': results, 'count': len(results)}


_MAX_VARIANT_OPTIONS = 15


def _taka(value) -> str:
    """Whole taka, rounded up, as every order total and invoice is (see
    order_pricing.ceil_taka). A discounted ৳324 x 0.9 was reaching the
    customer as "২৯১.৬০ টাকা" while the order would then charge ৳292."""
    from api.services.order_pricing import ceil_taka
    return str(ceil_taka(value))


def _variant_photos(product, variant, product_images: list) -> list:
    """Every photo of this variant's color (several when the product has more
    than one photo tagged with that color), else the product's untagged
    photos, else its first photo. Absolute URLs, at most 6."""
    visual_type_id = product.visual_attribute_type_id
    own = None
    if visual_type_id:
        own = next((av.attribute_value for av in variant.attribute_values.all()
                    if av.attribute_value.attribute_type_id == visual_type_id), None)
    picked = [img for img in product_images if own and img.visual_value_id == own.id]
    if not picked:
        picked = [img for img in product_images if not img.visual_value_id] or product_images[:1]
    return [f'{django_settings.BACKEND_URL}{img.image.url}' for img in picked[:6]]


def _variant_options(product, query: str = '') -> dict:
    """Each color/size option with its OWN price, stock and photos. Without
    this the model only saw one product-level price (the cheapest variant's)
    and one in-stock flag, so it quoted that price for every size and could
    not say which colors or sizes exist or are sold out.

    When the query names an option ("sobuj", "সবুজ", "size 6"), only the
    matching options are returned, so "show me the green one" shows the green
    one, not every color again."""
    variants = _active_variants(product)
    if len(variants) < 2:
        return {}
    product._channel = 'AI_CHATBOT'
    hidden = 0
    if query:
        query_words = _variant_words(query) | _variant_words(avro.parse(query))
        hits = [
            (sum(1 for bn, en in _variant_values(v) if (bn and bn <= query_words) or (en and en <= query_words)), v)
            for v in variants
        ]
        best = max(h for h, _ in hits)
        if best > 0:
            matching = [v for h, v in hits if h == best]
            hidden = len(variants) - len(matching)
            variants = matching
    options = []
    product_images = list(product.images.all())
    for v in variants[:_MAX_VARIANT_OPTIONS]:
        v.product = product  # the same instance, so the AI_CHATBOT channel's discount applies
        effective, base = v.effective_price, v.original_price
        photos = _variant_photos(product, v, product_images)
        options.append({
            'variant_id': str(v.id),
            'label_bn': _variant_label(v, True),
            'label_en': _variant_label(v, False),
            'price': _taka(effective),
            'original_price': _taka(base) if effective < base else None,
            'in_stock': v.stock_on_hand > 0,
            'image_url': photos[0] if photos else None,
            'images': photos,
        })
    prices = {o['price'] for o in options}
    return {
        'has_variants': True,
        'price_note': 'Lowest price among the variants; see variants for each one.' if len(prices) > 1 else None,
        'variants': options,
        'more_variants': max(0, len(variants) - _MAX_VARIANT_OPTIONS),
        'other_options_not_asked_for': hidden,
    }


def _get_current_discounts(limit: int = 10) -> dict:
    """Products with a real, currently-active price-cut (or free-delivery)
    discount right now — distinct from search_products, which needs a name/
    keyword to look anything up. A customer asking generically "what
    discounts do you have" has no product name to give, and before this the
    model had no tool for that at all, so it fell back to describing the
    referral/first-order/cashback programs only, silently omitting any real
    per-product sale. Scoped the same way _search_products already is
    (AI_CHATBOT channel — see Product._active_discount): a Discount scoped
    to just WEBSITE or just MOBILE_APP doesn't apply here, so it's excluded
    rather than listed as something orderable via chat that it isn't."""
    from api.services.product_service import ProductService
    qs = ProductService().list_products(has_discount=True)[:50]
    results = []
    for p in qs:
        p._channel = 'AI_CHATBOT'
        original = p.original_price
        effective = p.effective_price
        if not (original > 0 and effective < original):
            continue
        discount_percent = str((Decimal('100') * (1 - effective / original)).quantize(Decimal('0.1')))
        product_images = list(p.images.all())
        first_image = product_images[0] if product_images else None
        results.append({
            'product_id': str(p.id),
            'name_bn': p.name_bn,
            'name_en': p.name_en,
            'price': _taka(effective),
            'original_price': _taka(original),
            'discount_percent': discount_percent,
            'in_stock': p.stock_on_hand > 0,
            'url': f'/products/{p.slug}' if p.slug else None,
            'image_url': f'{django_settings.BACKEND_URL}{first_image.image.url}' if first_image else None,
        })
        if len(results) >= limit:
            break
    return {'products': results, 'count': len(results)}


def _get_delivery_charges() -> dict:
    dc = DeliveryCharge.get()
    return {
        'inside_dhaka': str(dc.inside_dhaka),
        'outside_dhaka': str(dc.outside_dhaka),
        'note': 'Heavier packages may cost more — the exact surcharge is set at delivery time.',
    }


def _get_referral_and_first_order_info() -> dict:
    s = SiteSetting.get()
    return {
        'referral_bonus_amount': str(s.referral_bonus_amount),
        'referral_bonus_description': "The referrer earns this amount as cashback once the "
            "customer they referred completes their first order.",
        'first_order_discount_percent': str(s.first_order_discount_percent),
        'first_order_discount_description': "A registered customer's very first self-checkout "
            "order automatically gets this percentage off, no code needed.",
    }


def _get_cashback_tiers() -> dict:
    tiers = CashbackTier.objects.filter(is_active=True).order_by('min_order_amount')
    return {
        'tiers': [{
            'min_order_amount': str(t.min_order_amount),
            'type': t.cashback_type,
            'value': str(t.cashback_value),
            'max_cashback': str(t.max_cashback) if t.max_cashback > 0 else None,
        } for t in tiers],
    }


def _search_blog_posts(query: str) -> dict:
    posts = (
        BlogPost.objects.filter(is_active=True, published_at__isnull=False)
        .filter(Q(title_bn__icontains=query) | Q(title_en__icontains=query))
        .order_by('-published_at')[:5]
    )
    return {'posts': [{
        'title_bn': p.title_bn,
        'title_en': p.title_en,
        # A full, absolute URL (not a relative path) — the model puts this
        # directly into a markdown link in its reply, and a relative path
        # like "/blog/slug" would resolve against whatever page the chat
        # widget happens to be embedded on, not necessarily the storefront.
        'url': f'{django_settings.FRONTEND_URL}/blog/{p.slug}' if p.slug else None,
    } for p in posts]}


def _get_contact_info() -> dict:
    s = SiteSetting.get()
    wa_number = _normalize_bd_phone(s.contact_phone) if s.contact_phone else None
    return {
        'whatsapp_url': f'https://wa.me/{wa_number}' if wa_number else None,
        'messenger_url': f'https://m.me/{_FACEBOOK_PAGE_ID}',
        'facebook_page_url': f'https://www.facebook.com/{_FACEBOOK_PAGE_ID}',
        'email': s.contact_email or _DEFAULT_EMAIL,
        'phone': s.contact_phone or None,
    }


_DHAKA_DISTRICTS = {'dhaka', 'ঢাকা'}


def _serialize_candidates(products: list) -> list:
    """Options to pick from. Products that share a name get their price and
    SKU in the name, so clicking or typing that text resolves to that one
    product (the photo shows which design it is)."""
    counts = {}
    for p in products:
        counts[_name_key(p)] = counts.get(_name_key(p), 0) + 1
    out = []
    for p in products:
        c = _serialize_candidate(p)
        if counts[_name_key(p)] > 1:
            c['name_bn'] = f'{c["name_bn"]} | ৳{c["price"]} | SKU: {p.sku}'
            c['name_en'] = f'{c["name_en"]} | ৳{c["price"]} | SKU: {p.sku}'
        out.append(c)
    return out


def _serialize_candidate(p) -> dict:
    p._channel = 'AI_CHATBOT'
    original = p.original_price
    effective = p.effective_price
    discount_percent = None
    if original > 0 and effective < original:
        discount_percent = str((Decimal('100') * (1 - effective / original)).quantize(Decimal('0.1')))
    product_images = list(p.images.all())
    first_image = product_images[0] if product_images else None
    return {
        'product_id': str(p.id),
        'variant_id': None,
        'name_bn': p.name_bn,
        'name_en': p.name_en,
        'price': _taka(effective),
        'original_price': _taka(original) if discount_percent else None,
        'discount_percent': discount_percent,
        'in_stock': p.stock_on_hand > 0,
        'image_url': f'{django_settings.BACKEND_URL}{first_image.image.url}' if first_image else None,
    }


def _active_variants(product) -> list:
    # `.all()` (not a fresh `.filter(is_active=True)` query) so this reuses
    # the `variants__...` prefetch_related already set up in _find_products
    # — a fresh filter() call would bypass the prefetch cache and re-hit the
    # DB once per product.
    return [v for v in product.variants.all() if v.is_active]


_BN_DIGITS = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')


def _variant_words(text: str) -> set:
    return {w for w in _word_set((text or '').translate(_BN_DIGITS)) if w}


def _variant_values(variant) -> list:
    """(bn words, en words) for each attribute value of the variant, e.g. a
    "Red, 6" variant gives [({'লাল'}, {'red'}), ({'6'}, {'6'})]. Reads the
    prefetched attribute values (no query per variant)."""
    return [
        (_variant_words(av.attribute_value.value_bn), _variant_words(av.attribute_value.value_en))
        for av in variant.attribute_values.all()
    ]


def _variant_label(variant, is_bn: bool) -> str:
    """Same text as ProductVariant.label(), from the prefetched values."""
    values = sorted(variant.attribute_values.all(), key=lambda av: av.attribute_value.attribute_type.code)
    return ', '.join(av.attribute_value.label(is_bn) for av in values)


def _resolve_variant_for_query(product, query: str, active_variants: list):
    """Decides which ProductVariant (if any) a free-text product_query
    refers to. Returns (variant_or_None, ambiguous: bool, options: list),
    options being the variants to offer when ambiguous (narrowed by any
    color/size words the customer did give, in-stock first):
    - (None, False): product has no variants (or exactly one) — use it
      directly, product-level price/stock is correct as-is.
    - (variant, False): exactly one variant's full label (e.g. "Gold, 6"),
      in either language, is contained in the query — mirrors the system
      prompt's own existing guidance that a customer's color/size words
      should narrow the match.
    - (None, True): product has multiple variants and the query didn't
      clearly pick one — caller must disambiguate, never guess (that's the
      actual bug being fixed: silently defaulting to the cheapest variant)."""
    if len(active_variants) <= 1:
        return (active_variants[0] if active_variants else None), False, []
    # Banglish ("lal", "holud") and Bangla digits ("সাইজ ৬") must match a
    # label stored as "লাল" / "6", so the query is compared in every form.
    query_words = _variant_words(query) | _variant_words(avro.parse(query))
    scored = []
    for v in active_variants:
        values = _variant_values(v)
        hit = sum(
            1 for bn_words, en_words in values
            if (bn_words and bn_words <= query_words) or (en_words and en_words <= query_words)
        )
        scored.append((hit, len(values), v))
    full = [v for hit, total, v in scored if total and hit == total]
    if len(full) == 1:
        return full[0], False, []
    best = max(hit for hit, _, _ in scored)
    if full:
        narrowed = full
    elif best > 0:
        # A partial pick: "লাল" on a color × size product leaves only the red
        # sizes to choose from, not every variant of the product again.
        narrowed = [v for hit, _, v in scored if hit == best]
        if len(narrowed) == 1:
            return narrowed[0], False, []
    else:
        narrowed = list(active_variants)
    # In-stock options first; a customer rarely wants the sold-out one.
    narrowed.sort(key=lambda v: v.stock_on_hand <= 0)
    return None, True, narrowed


def _variant_image_url(product, variant, product_images: list) -> str | None:
    """A variant whose distinguishing attribute matches the product's own
    visual_attribute_type (almost always Color) gets its matching photo,
    mirroring the website's VariantSelectModal image-swap logic — falls
    back to the product's first photo otherwise, same as every other
    candidate/preview image in this file."""
    visual_type_id = product.visual_attribute_type_id
    if visual_type_id:
        own_value = next(
            (av.attribute_value for av in variant.attribute_values.all()
             if av.attribute_value.attribute_type_id == visual_type_id),
            None,
        )
        if own_value:
            match = next((img for img in product_images if img.visual_value_id == own_value.id), None)
            if match:
                return match.image.url
    return product_images[0].image.url if product_images else None


def _serialize_variant_candidate(product, variant, product_images: list) -> dict:
    # The variant label is folded directly into name_bn/name_en (not just a
    # separate field) because clicking a candidate card in the chat widget
    # re-sends THIS TEXT as the customer's next message (see
    # SupportChatWidget.tsx's handleSelectCandidate) — the whole pipeline is
    # text-driven, there's no structured "candidate id" round-trip. Folding
    # the label in means _resolve_variant_for_query reliably re-resolves it
    # (the label's own words are now guaranteed present in the query),
    # instead of bouncing back into the same disambiguation forever.
    product._channel = 'AI_CHATBOT'
    variant.product = product  # the same instance, so the AI_CHATBOT channel's discount applies
    base = variant.price_override if variant.price_override is not None else product.unit_price
    effective = variant.effective_price
    discount_percent = None
    if base > 0 and effective < base:
        discount_percent = str((Decimal('100') * (1 - effective / base)).quantize(Decimal('0.1')))
    label_bn = _variant_label(variant, True)
    label_en = _variant_label(variant, False)
    image_url = _variant_image_url(product, variant, product_images)
    return {
        'product_id': str(product.id),
        'variant_id': str(variant.id),
        'name_bn': f'{product.name_bn} | {label_bn}' if label_bn else product.name_bn,
        'name_en': f'{product.name_en} | {label_en}' if label_en else product.name_en,
        'price': _taka(effective),
        'original_price': _taka(base) if discount_percent else None,
        'discount_percent': discount_percent,
        'in_stock': variant.stock_on_hand > 0,
        'image_url': f'{django_settings.BACKEND_URL}{image_url}' if image_url else None,
    }


def _resolve_order_items(items: list):
    """Resolves each {'product_query', 'quantity'} entry to a real (Product,
    qty, variant_or_None) triple, or returns an error. Shared by propose_order
    (preview only, no DB writes) and create_order (the real thing) so both
    agree on exactly which product (and variant) an ambiguous or fuzzy query
    resolves to.

    Returns (resolved, error_message, candidates) — candidates is a list of
    brief product/variant dicts (product_id, variant_id, name, price, image)
    the frontend can render as clickable options, populated only when
    error_message is an ambiguous-match error; None otherwise."""
    if not items:
        return None, 'At least one product is required to place an order.', None
    resolved = []
    for entry in items:
        product_query = str(entry.get('product_query', '')).strip()
        if not product_query:
            return None, 'Each item needs a product name.', None
        matches = _find_products(product_query, limit=5)
        if not matches:
            return None, f'No product found matching "{product_query}". Try search_products again with a different name.', None
        if len(matches) > 1:
            names = [c['name_en'] or c['name_bn'] for c in _serialize_candidates(matches)]
            return (
                None,
                f'"{product_query}" matches multiple products: {names}. The customer has already '
                f'been shown these as clickable options in the app — just briefly ask them to pick '
                f'one, do not re-list the product names yourself.',
                _serialize_candidates(matches),
            )
        product = matches[0]
        active_variants = _active_variants(product)
        variant, ambiguous, options = _resolve_variant_for_query(product, product_query, active_variants)
        if ambiguous:
            product_images = list(product.images.all())
            return (
                None,
                f'"{product_query}" matches "{product.name_en or product.name_bn}", which has '
                f'{len(options)} matching variants (different colors/sizes). The customer has already been '
                f'shown these as clickable options in the app — just briefly ask them to pick one, '
                f'do not re-list the variant names yourself.',
                [_serialize_variant_candidate(product, v, product_images) for v in options],
            )
        if variant is not None:
            variant.product = product  # see _build_order_preview's note on why
        try:
            qty = max(1, int(entry.get('quantity') or 1))
        except (TypeError, ValueError):
            qty = 1
        resolved.append((product, qty, variant))
    return resolved, None, None


def _resolve_items_by_id(items: list):
    """Resolves items by the exact product_id (and, for a variant-bearing
    product, variant_id) a prior propose_order call already pinned down — no
    text search, so no ambiguity is possible. Used by create_order in
    preference to re-guessing from the model's own product_query text, which
    can drift from what was actually shown/agreed to once the customer has
    answered a few more messages (e.g. the model later refers to a product
    only by a generic word like "necklace", which can match several real
    products even though the customer's exact pick was already resolved
    earlier in the same order).

    Returns (resolved, error_message, candidates) — candidates is always
    None here (id-based lookup can't be ambiguous), kept only so callers can
    unpack both resolvers the same way."""
    resolved = []
    for entry in items:
        try:
            product = Product.objects.select_related('category').prefetch_related(
                'images', 'variants__attribute_values__attribute_value__attribute_type',
            ).get(id=entry.get('product_id'), is_active=True)
        except (Product.DoesNotExist, ValueError, TypeError):
            return None, 'One of the previously selected products is no longer available. Please search for it again.', None
        variant = None
        if entry.get('variant_id'):
            variant = next(
                (v for v in product.variants.all() if str(v.id) == str(entry['variant_id']) and v.is_active),
                None,
            )
            if variant is None:
                return None, 'The previously selected variant is no longer available. Please search for it again.', None
            variant.product = product  # see _build_order_preview's note on why
        try:
            qty = max(1, int(entry.get('quantity') or 1))
        except (TypeError, ValueError):
            qty = 1
        resolved.append((product, qty, variant))
    return resolved, None, None


def _build_order_preview(
    resolved: list, district: str | None,
    customer_name: str | None = None, phone: str | None = None, address: str | None = None,
) -> dict:
    """Turns a resolved (Product, qty, variant_or_None) list into the preview
    dict the frontend renders — product images, prices, delivery charge,
    grand total, and the delivery summary once known. Shared by propose_order
    and the incremental add/remove-item tools below, so all three build the
    identical shape.

    When a line has a variant, price/stock MUST come from the variant
    (ProductVariant.effective_price/stock_on_hand), never the product's own
    (which is the cheapest-variant fallback — exactly the bug this whole
    variant-resolution pass fixes). `variant.product = product` is set by
    every resolver above before this runs: accessing `variant.product`
    without that would re-query a fresh Product instance that never got
    `._channel` set, silently breaking the channel-scoped active-discount
    lookup `effective_price` depends on."""
    preview_items = []
    subtotal = Decimal('0')
    for product, qty, variant in resolved:
        product._channel = 'AI_CHATBOT'
        if variant is not None:
            effective = variant.effective_price
            stock = variant.stock_on_hand
            label_bn, label_en = variant.label(True), variant.label(False)
        else:
            effective = product.effective_price
            stock = product.stock_on_hand
            label_bn = label_en = ''
        line_total = effective * qty
        subtotal += line_total
        product_images = list(product.images.all())
        image_url = _variant_image_url(product, variant, product_images) if variant is not None else (
            product_images[0].image.url if product_images else None
        )
        preview_items.append({
            'product_id': str(product.id),
            'variant_id': str(variant.id) if variant is not None else None,
            # Variant label folded into the displayed name (not just kept in
            # the separate variant_label_* fields) — same reasoning as
            # _serialize_variant_candidate: remove_order_item matches an
            # item by this exact name text, and two different variants of
            # the same product are different lines that must stay
            # distinguishable by name, not just by id.
            'name_bn': f'{product.name_bn} | {label_bn}' if label_bn else product.name_bn,
            'name_en': f'{product.name_en} | {label_en}' if label_en else product.name_en,
            'variant_label_bn': label_bn,
            'variant_label_en': label_en,
            'quantity': qty,
            'unit_price': str(effective),
            'line_total': str(line_total),
            'in_stock': stock >= qty,
            'image_url': f'{django_settings.BACKEND_URL}{image_url}' if image_url else None,
        })

    dc = DeliveryCharge.get()
    delivery = dc.inside_dhaka if (district or '').strip().lower() in _DHAKA_DISTRICTS else dc.outside_dhaka
    grand_total = subtotal + delivery

    return {
        'items': preview_items,
        'subtotal': str(subtotal),
        'delivery_charge': str(delivery),
        'grand_total': str(grand_total),
        'payment_method': 'COD (Cash on Delivery)',
        'customer_name': (customer_name or '').strip() or None,
        'phone': (phone or '').strip() or None,
        'address': (address or '').strip() or None,
        'district': (district or '').strip() or None,
    }


def _merge_id_item(id_items: list, product_id: str, variant_id: str | None, qty: int) -> None:
    """Adds qty to an existing (product_id, variant_id) line if one already
    exists in id_items, else appends a new line. variant_id is part of the
    identity on purpose — two different variants of the same product (e.g.
    Gold vs. Silver) are different order lines with different prices/stock,
    never one line whose quantities should be added together."""
    for it in id_items:
        if it['product_id'] == product_id and it.get('variant_id') == variant_id:
            it['quantity'] += qty
            return
    id_items.append({'product_id': product_id, 'variant_id': variant_id, 'quantity': qty})


def _propose_order(
    items: list, district: str,
    customer_name: str | None = None, phone: str | None = None, address: str | None = None,
    current_order: dict | None = None,
) -> dict:
    """Resolves items and computes delivery charge/total WITHOUT placing the
    order — no DB writes, no stock deduction. Lets the frontend show a real
    preview (product images, prices, delivery charge, grand total, and the
    delivery name/phone/address once known) plus a Confirm button before the
    customer commits to anything.

    customer_name/phone/address are optional since an early preview (before
    those are collected) is still useful for showing prices — but once known,
    echoing them back here is what lets the preview show a full delivery
    summary, not just the product list.

    current_order: merged in defensively, not trusted to the model's own
    discipline — the system prompt already tells it to use add_order_item
    instead of re-calling propose_order once an order exists (re-typing the
    full item list from memory is exactly what's been observed dropping
    earlier items), but LLMs don't follow instructions with 100% reliability.
    Merging here means even a model that calls this tool at the wrong moment
    can't silently wipe out items the customer already added — same
    protection add_order_items_by_id already gives the checkbox UI path."""
    resolved, error, candidates = _resolve_order_items(items)
    if error:
        return {'error': error, 'candidates': candidates} if candidates else {'error': error}

    existing_items = (current_order or {}).get('items') or []
    if existing_items:
        id_items = [
            {'product_id': it['product_id'], 'variant_id': it.get('variant_id'), 'quantity': it['quantity']}
            for it in existing_items
        ]
        for product, qty, variant in resolved:
            _merge_id_item(id_items, str(product.id), str(variant.id) if variant else None, qty)
        resolved, error, _ = _resolve_items_by_id(id_items)
        if error:
            return {'error': error}

    # New, explicit values win; otherwise carry forward whatever the order
    # already had rather than letting a partial re-call blank it out.
    current_order = current_order or {}
    district = district or current_order.get('district')
    customer_name = customer_name or current_order.get('customer_name')
    phone = phone or current_order.get('phone')
    address = address or current_order.get('address')
    return _build_order_preview(resolved, district, customer_name, phone, address)


def _add_order_item(product_query: str, quantity, current_order: dict | None = None) -> dict:
    """Adds ONE product to the order already being built, merging
    deterministically with whatever is already in current_order (the last
    preview shown to the customer, echoed back by the frontend) — the model
    never has to re-list every item already in the cart from memory, which
    it has been observed to silently drop items doing when composing a full
    propose_order call by hand."""
    if not current_order or not current_order.get('items'):
        return {'error': 'No order in progress yet — call propose_order first (with the district) to start one.'}

    matches = _find_products(product_query, limit=5)
    if not matches:
        return {'error': f'No product found matching "{product_query}". Try search_products again with a different name.'}
    if len(matches) > 1:
        return {
            'error': (
                f'"{product_query}" matches multiple products. The customer has already been '
                f'shown these as clickable options — just briefly ask them to pick one.'
            ),
            'candidates': _serialize_candidates(matches),
        }
    product = matches[0]
    active_variants = _active_variants(product)
    variant, ambiguous, options = _resolve_variant_for_query(product, product_query, active_variants)
    if ambiguous:
        product_images = list(product.images.all())
        return {
            'error': (
                f'"{product_query}" matches "{product.name_en or product.name_bn}", which has '
                f'{len(options)} matching variants (different colors/sizes). The customer has already been '
                f'shown these as clickable options — just briefly ask them to pick one.'
            ),
            'candidates': [_serialize_variant_candidate(product, v, product_images) for v in options],
        }
    try:
        qty = max(1, int(quantity or 1))
    except (TypeError, ValueError):
        qty = 1

    id_items = [
        {'product_id': it['product_id'], 'variant_id': it.get('variant_id'), 'quantity': it['quantity']}
        for it in current_order['items']
    ]
    _merge_id_item(id_items, str(product.id), str(variant.id) if variant else None, qty)

    resolved, error, _ = _resolve_items_by_id(id_items)
    if error:
        return {'error': error}
    return _build_order_preview(
        resolved, current_order.get('district'),
        current_order.get('customer_name'), current_order.get('phone'), current_order.get('address'),
    )


def add_order_items_by_id(id_pairs: list, current_order: dict | None = None) -> dict:
    """Used by both the checkbox multi-select "Order selected" path AND a
    disambiguation-candidate click — unlike _add_order_item above (which
    resolves ONE product from the model's own text guess, with all the
    name-collision/ambiguity risk that implies), every (product_id,
    variant_id) pair here came straight from a real search_products/
    candidates result the customer already saw. No text matching, no LLM
    call, no ambiguity possible — purely deterministic, so it's called
    directly from the view, never routed through the Gemini tool-calling
    loop at all.

    This is also why candidate clicks resolve this way instead of re-sending
    the candidate's name as a chat message: two candidates can share an
    IDENTICAL display name (e.g. the same product listed twice in the
    catalog at different prices — observed in production), which made
    re-sending that name as "the answer" re-trigger the exact same
    ambiguity forever, since the model had no way to tell which one the
    customer meant from text alone.

    id_pairs: list of (product_id, variant_id | None) tuples."""
    existing_items = (current_order or {}).get('items') or []
    id_items = [
        {'product_id': it['product_id'], 'variant_id': it.get('variant_id'), 'quantity': it['quantity']}
        for it in existing_items
    ]
    seen = set()
    for product_id, variant_id in id_pairs:
        key = (str(product_id), str(variant_id) if variant_id else None)
        if key in seen:  # de-dup, preserve order
            continue
        seen.add(key)
        _merge_id_item(id_items, key[0], key[1], 1)

    resolved, error, _ = _resolve_items_by_id(id_items)
    if error:
        return {'error': error}
    current_order = current_order or {}
    return _build_order_preview(
        resolved, current_order.get('district'),
        current_order.get('customer_name'), current_order.get('phone'), current_order.get('address'),
    )


def _remove_order_item(product_query: str, current_order: dict | None = None) -> dict:
    """Removes ONE product from the order already being built, identified by
    name against what's currently IN the cart (not the whole catalog) — the
    rest of the order carries forward automatically, same reasoning as
    add_order_item."""
    if not current_order or not current_order.get('items'):
        return {'error': 'No order in progress to remove an item from.'}

    query_norm = product_query.strip().lower()
    # Exact match first (handles clicking a candidate button, which sends
    # back the item's exact stored name — should always resolve to exactly
    # one item, unambiguously).
    exact = [
        it for it in current_order['items']
        if query_norm in (it['name_bn'].strip().lower(), it['name_en'].strip().lower())
    ]
    if len(exact) == 1:
        matches_in_cart = exact
    else:
        # Fall back to whole-word scoring (same principle as _find_products'
        # relevance ranking) — NOT a plain "any shared word" check, which
        # falsely tied together every item that merely shared a generic
        # connector word like "ডিজাইনার" (designer) or "ও" (and), even when
        # the customer specified one item's full, distinct name.
        query_words = _word_set(product_query)
        scored = [
            (len(query_words & _word_set(f"{it['name_bn']} {it['name_en']}")), it)
            for it in current_order['items']
        ]
        best_score = max(score for score, _ in scored)
        matches_in_cart = [it for score, it in scored if score == best_score] if best_score > 0 else []
    if not matches_in_cart:
        return {'error': f'"{product_query}" is not in the current order.'}
    if len(matches_in_cart) > 1:
        return {'error': f'"{product_query}" matches more than one item currently in the order — ask the customer to name the exact one to remove.'}
    if len(current_order['items']) == 1:
        return {'error': "That's the only item in the order — if the customer no longer wants to order at all, just don't call create_order."}

    remove_id = matches_in_cart[0]['product_id']
    remove_variant_id = matches_in_cart[0].get('variant_id')
    id_items = [
        {'product_id': it['product_id'], 'variant_id': it.get('variant_id'), 'quantity': it['quantity']}
        for it in current_order['items']
        if not (it['product_id'] == remove_id and it.get('variant_id') == remove_variant_id)
    ]
    resolved, error, _ = _resolve_items_by_id(id_items)
    if error:
        return {'error': error}
    return _build_order_preview(
        resolved, current_order.get('district'),
        current_order.get('customer_name'), current_order.get('phone'), current_order.get('address'),
    )


def _show_order_summary(current_order: dict | None = None) -> dict:
    """Re-displays the order already being built, completely unchanged. The
    frontend only redraws the order card on turns where an order tool is
    actually called — so if the customer asks to see their order again after
    talking about something else in between, without this the model has
    nothing to call and the card just wouldn't reappear."""
    if not current_order or not current_order.get('items'):
        return {'error': 'No order in progress yet.'}
    return current_order


# How long a completed order's confirmation stays cached under its
# idempotency key — long enough to cover a realistic retry/double-tap
# window, short enough that a customer genuinely re-ordering the exact same
# cart a few minutes later isn't silently blocked.
_ORDER_IDEMPOTENCY_TTL = 120
_ORDER_IN_PROGRESS = 'IN_PROGRESS'


def _order_idempotency_key(resolved_items: list, customer_name: str, phone: str, address: str, district: str) -> str:
    """One stable key per distinct (items, customer) order attempt — used to
    make a retried/duplicated create_order call for the SAME pending order a
    no-op instead of placing a second real order. Sorted so the key doesn't
    change just because items were resolved in a different order."""
    item_sig = '|'.join(sorted(
        f"{i['product_id']}:{i.get('variant_id') or ''}:{i['quantity']}" for i in resolved_items
    ))
    raw = f'{item_sig}||{customer_name.strip().lower()}||{phone.strip()}||{address.strip().lower()}||{(district or "").strip().lower()}'
    return 'ai_chat_order:' + hashlib.sha256(raw.encode()).hexdigest()


def _find_recent_matching_order(phone: str, resolved_items: list):
    """Defensive fallback for the one race the in-memory idempotency cache
    can't see: the checkout HTTP call times out/errors on OUR end, but the
    order was actually committed on the OTHER end (the request reached the
    view, which already returned 201, before our socket read failed). Without
    this, the customer sees an error, retries, and a second real order gets
    placed for something that already succeeded. Scoped tight (same phone,
    same channel, last 2 minutes, same item count) specifically to avoid
    this narrow window — not a general duplicate-order detector."""
    cutoff = timezone.now() - timedelta(minutes=2)
    candidates = SalesOrder.objects.filter(
        shipping_phone=phone, source='AI_CHATBOT', created_at__gte=cutoff,
    ).prefetch_related('items').order_by('-created_at')[:5]
    for order in candidates:
        if order.items.count() == len(resolved_items):
            return order
    return None


def _bangla_qr_link(order_number: str | None) -> str | None:
    """Optional advance payment for an AI order, which is always placed as
    COD. The same public pay-qr page staff send from the admin: the customer
    sees the Bangla QR and uploads a receipt, and only then does the order
    switch to Bangla QR payment for staff to verify. None when Bangla QR is
    switched off or the order can no longer take it."""
    from api.models import PaymentMethod
    from api.services.order_service import can_use_qr_link
    if not order_number:
        return None
    try:
        if not PaymentMethod.objects.filter(code='MANUAL_QR', is_enabled=True).exists():
            return None
        order = SalesOrder.objects.filter(order_number=order_number).first()
        if not order or not can_use_qr_link(order):
            return None
        if order.payment_method != 'MANUAL_QR':
            # Lets the pay-qr page accept a receipt for this COD order.
            SalesOrder.objects.filter(pk=order.pk).update(qr_link_sent_at=timezone.now())
        return f'{django_settings.FRONTEND_URL}/bn/pay-qr/{order.legacy_uuid}'
    except Exception as e:
        logger.error(f'Support chat could not make a Bangla QR link for {order_number}: {e}', exc_info=True)
        return None


def _create_order(
    items: list, customer_name: str, phone: str, address: str, district: str,
    pending_items: list | None = None,
) -> dict:
    """Places a real order — possibly multiple different products in one order,
    matching how a normal cart checkout works — by calling the existing public
    guest-checkout API (POST /api/guest/checkout/). Not a separate/duplicated
    code path: this gets exactly the same validation, stock deduction, and
    admin notifications as every other order in this app, and lands as
    PENDING for staff to review like any other order.

    items: [{'product_query': str, 'quantity': int}, ...] — the model's own
    guess at what's being ordered, used only as a fallback.

    pending_items: [{'product_id': str, 'quantity': int}, ...] — the exact
    products the customer already saw and agreed to in the last propose_order
    preview (echoed back by the frontend). Preferred over `items` whenever
    present: it's a resolved-by-ID snapshot the customer confirmed, so it
    can't suffer the ambiguity a fresh text search can (e.g. the model later
    referring to a product only as "the necklace", which may match several
    real products even though the customer's exact pick was already pinned
    down earlier in the same order)."""
    if pending_items:
        resolved, error, candidates = _resolve_items_by_id(pending_items)
    else:
        resolved, error, candidates = _resolve_order_items(items)
    if error:
        return {'error': error, 'candidates': candidates} if candidates else {'error': error}

    resolved_items = [
        {
            'product_id': str(product.id),
            'quantity': qty,
            **({'variant_id': str(variant.id)} if variant is not None else {}),
        }
        for product, qty, variant in resolved
    ]
    order_summary = [
        {
            'product': (
                f'{product.name_en or product.name_bn} ({variant.label(False) or variant.label(True)})'
                if variant is not None else (product.name_en or product.name_bn)
            ),
            'quantity': qty,
        }
        for product, qty, variant in resolved
    ]

    if not (customer_name and str(customer_name).strip() and phone and str(phone).strip() and address and str(address).strip()):
        return {'error': 'Name, phone, and address are all required before placing an order.'}

    # Idempotency guard — see _order_idempotency_key/_find_recent_matching_order
    # docstrings. cache.add only succeeds if the key doesn't already exist,
    # so it also doubles as a cheap mutex: a genuinely concurrent second call
    # (double-tap Confirm, or a slow-but-still-in-flight first request)
    # can't both pass this and both reach the checkout endpoint.
    idem_key = _order_idempotency_key(resolved_items, str(customer_name), str(phone), str(address), district)
    if not cache.add(idem_key, _ORDER_IN_PROGRESS, timeout=30):
        cached = cache.get(idem_key)
        if isinstance(cached, dict):
            # A previous call for this exact order already succeeded —
            # replay that result instead of placing a second real order.
            return cached
        return {'error': 'This order is already being processed — please wait a moment before trying again.'}

    payload = {
        'items': resolved_items,
        'name_bn': customer_name,
        'name_en': customer_name,
        'phone': phone,
        'address_bn': address,
        'address_en': address,
        'district': district or '',
        'payment_method': 'COD',
        'placed_via_ai': True,
    }
    try:
        resp = requests.post(f'{django_settings.BACKEND_URL}/api/cart/guest-checkout/', json=payload, timeout=15)
    except Exception as e:
        logger.error(f'Support chat order creation request failed (connection): {e}', exc_info=True)
        # The request may have actually succeeded server-side despite our
        # socket read failing (see _find_recent_matching_order) — check
        # before telling the customer it failed and inviting a retry that
        # would otherwise place a genuine duplicate order.
        existing = _find_recent_matching_order(str(phone), resolved_items)
        if existing:
            result = {
                'success': True,
                'order_number': existing.order_number,
                'items': order_summary,
                'grand_total': str(existing.grand_total),
                'payment_method': 'COD (Cash on Delivery)',
                'status': existing.status,
                'bangla_qr_payment_link': _bangla_qr_link(existing.order_number),
            }
            cache.set(idem_key, result, timeout=_ORDER_IDEMPOTENCY_TTL)
            return result
        cache.delete(idem_key)
        return {'error': 'Could not reach the order system right now. Please ask the customer to try again shortly.'}

    try:
        body = resp.json()
    except ValueError:
        logger.error(
            f'Support chat order creation got a non-JSON response | status={resp.status_code} | '
            f'url={resp.url} | body={resp.text[:1000]!r}'
        )
        cache.delete(idem_key)
        return {'error': 'The order system returned an unexpected response. Please ask the customer to try again shortly.'}

    if resp.status_code >= 400:
        cache.delete(idem_key)
        return {'error': body.get('errors') or body.get('message') or 'Order could not be placed.'}

    data = body.get('data', {})
    result = {
        'success': True,
        'order_number': data.get('order_number'),
        'items': order_summary,
        'grand_total': data.get('grand_total'),
        'payment_method': 'COD (Cash on Delivery)',
        'status': data.get('status'),
        'bangla_qr_payment_link': _bangla_qr_link(data.get('order_number')),
    }
    cache.set(idem_key, result, timeout=_ORDER_IDEMPOTENCY_TTL)
    return result


_TOOL_DISPATCH = {
    'search_products': _search_products,
    'get_current_discounts': _get_current_discounts,
    'get_delivery_charges': _get_delivery_charges,
    'get_referral_and_first_order_info': _get_referral_and_first_order_info,
    'get_cashback_tiers': _get_cashback_tiers,
    'search_blog_posts': _search_blog_posts,
    'get_contact_info': _get_contact_info,
    'propose_order': _propose_order,
    'add_order_item': _add_order_item,
    'remove_order_item': _remove_order_item,
    'show_order_summary': _show_order_summary,
    'create_order': _create_order,
}

_FUNCTION_DECLARATIONS = [
    types.FunctionDeclaration(
        name='search_products',
        description="Search the live product catalog by name or description keywords. The catalog "
            "is in Bangla: write the query in Bangla product words (e.g. \"লাড্ডু গোপাল শীতের পোশাক সাইজ ৫\"), "
            "keeping every color/size/material/season detail the customer gave. Returns "
            "current price, any active discount, and stock status. ALWAYS pass min_price/max_price "
            "when the customer states a budget or price range (e.g. \"under 200 taka\", \"500-1000 "
            "টাকার মধ্যে\") — never rely on filtering the results yourself in your reply text, since "
            "the product cards shown to the customer come straight from this tool's own results.",
        parameters={
            'type': 'object',
            'properties': {
                'query': {'type': 'string', 'description': 'Product name or keyword to search for'},
                'min_price': {'type': 'number', 'description': 'Lowest acceptable price in taka, if the customer gave one (omit if no lower bound)'},
                'max_price': {'type': 'number', 'description': 'Highest acceptable price in taka, if the customer gave one (e.g. "under 200" -> 200; omit if no upper bound)'},
            },
            'required': ['query'],
        },
    ),
    types.FunctionDeclaration(
        name='get_current_discounts',
        description='Get products that currently have a real, active price-cut or free-delivery '
            'discount applied right now. Use this when the customer asks generically about '
            '"current discounts"/"চলতি ছাড়"/"কি কি ছাড় আছে" without naming a specific product — '
            'search_products needs a name/keyword and will not surface this.',
        parameters={'type': 'object', 'properties': {}},
    ),
    types.FunctionDeclaration(
        name='get_delivery_charges',
        description='Get the current delivery charges for inside and outside Dhaka.',
        parameters={'type': 'object', 'properties': {}},
    ),
    types.FunctionDeclaration(
        name='get_referral_and_first_order_info',
        description='Get the current referral bonus amount and first-order discount percentage.',
        parameters={'type': 'object', 'properties': {}},
    ),
    types.FunctionDeclaration(
        name='get_cashback_tiers',
        description='Get the current cashback tiers customers earn based on order amount.',
        parameters={'type': 'object', 'properties': {}},
    ),
    types.FunctionDeclaration(
        name='search_blog_posts',
        description='Search published blog articles by title keywords.',
        parameters={
            'type': 'object',
            'properties': {'query': {'type': 'string', 'description': 'Keyword to search blog titles for'}},
            'required': ['query'],
        },
    ),
    types.FunctionDeclaration(
        name='get_contact_info',
        description='Get PujariGhar\'s current contact options: WhatsApp link, Messenger link, '
            'Facebook page link, email, and phone number.',
        parameters={'type': 'object', 'properties': {}},
    ),
]

# Kept separate from _FUNCTION_DECLARATIONS and only appended when
# SiteSetting.ai_ordering_enabled is on — see answer() below. Placing a real
# order is meaningfully riskier than the read-only lookups above, so it's
# opt-in rather than available the moment a Gemini key is configured.
_PROPOSE_ORDER_DECLARATION = types.FunctionDeclaration(
    name='propose_order',
    description=(
        "Builds an order PREVIEW — resolved products with images, unit prices, delivery "
        "charge, and grand total — WITHOUT placing anything (no stock deduction, nothing "
        "saved). The frontend shows this preview to the customer automatically with a "
        "Confirm button, so do NOT repeat the full price breakdown yourself in your reply — "
        "just briefly reference it (e.g. \"Here's your order summary below, shall I place it?\"). "
        "Always call this before create_order, once every product is identified and you have "
        "the customer's delivery district. Once you also know the customer's name, phone, and "
        "address, ALWAYS pass those too (call propose_order again with them if you called it "
        "earlier without them) — the preview then also shows the full delivery summary, not just "
        "the product list, so the customer can review everything together before confirming."
    ),
    parameters={
        'type': 'object',
        'properties': {
            'items': {
                'type': 'array',
                'description': 'One entry per distinct product the customer wants to order',
                'items': {
                    'type': 'object',
                    'properties': {
                        'product_query': {'type': 'string', 'description': 'Exact product name to order'},
                        'quantity': {'type': 'integer', 'description': 'Number of units to order'},
                    },
                    'required': ['product_query', 'quantity'],
                },
            },
            'district': {'type': 'string', 'description': 'District, e.g. Dhaka, Chattogram — determines the delivery charge'},
            'customer_name': {'type': 'string', 'description': "Customer's full name, once known"},
            'phone': {'type': 'string', 'description': 'Bangladeshi mobile number, once known'},
            'address': {'type': 'string', 'description': 'Full delivery address, once known'},
        },
        'required': ['items', 'district'],
    },
)

_ADD_ORDER_ITEM_DECLARATION = types.FunctionDeclaration(
    name='add_order_item',
    description=(
        "Adds ONE product to the order that's already being built (i.e. propose_order has "
        "already been called at least once this conversation). ALWAYS prefer this over calling "
        "propose_order again with a full item list when the customer just wants to add one more "
        "thing — propose_order's full list requires you to correctly remember and re-type every "
        "item already in the order, which is error-prone over a long conversation; this only "
        "needs the ONE new item, everything else already in the order carries forward "
        "automatically and correctly. Returns the updated preview, same shape as propose_order."
    ),
    parameters={
        'type': 'object',
        'properties': {
            'product_query': {'type': 'string', 'description': 'Exact product name to add'},
            'quantity': {'type': 'integer', 'description': 'Number of units to add'},
        },
        'required': ['product_query', 'quantity'],
    },
)

_REMOVE_ORDER_ITEM_DECLARATION = types.FunctionDeclaration(
    name='remove_order_item',
    description=(
        "Removes ONE product from the order that's already being built. Identify it by the "
        "name it was ordered under — everything else already in the order carries forward "
        "automatically. Returns the updated preview, same shape as propose_order."
    ),
    parameters={
        'type': 'object',
        'properties': {
            'product_query': {'type': 'string', 'description': 'Name of the product to remove, as it appears in the order'},
        },
        'required': ['product_query'],
    },
)

_SHOW_ORDER_SUMMARY_DECLARATION = types.FunctionDeclaration(
    name='show_order_summary',
    description=(
        "Re-displays the order that's already being built, completely unchanged. Use this "
        "whenever the customer asks to see their order/cart/summary again — e.g. after asking "
        "about something else in between — instead of describing the items yourself in text. "
        "Takes no arguments."
    ),
    parameters={'type': 'object', 'properties': {}},
)

_CREATE_ORDER_DECLARATION = types.FunctionDeclaration(
    name='create_order',
    description=(
        "Places a real Cash-on-Delivery order — one or MORE different products in a single "
        "order, same as a normal cart checkout. Only call this after every product has been "
        "identified via search_products, the customer has provided their name, phone, address, "
        "and district, AND has explicitly confirmed they want to order in a follow-up message "
        "after seeing a summary. Never call this speculatively."
    ),
    parameters={
        'type': 'object',
        'properties': {
            'items': {
                'type': 'array',
                'description': 'One entry per distinct product the customer wants to order',
                'items': {
                    'type': 'object',
                    'properties': {
                        'product_query': {'type': 'string', 'description': 'Exact product name to order'},
                        'quantity': {'type': 'integer', 'description': 'Number of units to order'},
                    },
                    'required': ['product_query', 'quantity'],
                },
            },
            'customer_name': {'type': 'string', 'description': "Customer's full name"},
            'phone': {'type': 'string', 'description': 'Bangladeshi mobile number, e.g. 01XXXXXXXXX'},
            'address': {'type': 'string', 'description': 'Full delivery address'},
            'district': {'type': 'string', 'description': 'District, e.g. Dhaka, Chattogram — determines the delivery charge'},
        },
        'required': ['items', 'customer_name', 'phone', 'address', 'district'],
    },
)


def is_configured() -> bool:
    return bool(SiteSetting.get().gemini_api_key)


def describe_image_for_search(image_bytes: bytes, mime_type: str) -> str:
    """Turns a customer-sent photo into a short text search query (e.g. "লাল
    শাড়ি") via Gemini's vision input, so it can flow into the exact same
    _find_products/answer() pipeline as a normal typed message — no separate
    image-aware product-matching path needed. Used by the WhatsApp
    integration, which has no other way to let a customer "search by photo"
    the way the website's text box does."""
    s = SiteSetting.get()
    if not s.gemini_api_key:
        return ''
    client = genai.Client(
        api_key=s.gemini_api_key,
        http_options=types.HttpOptions(
            timeout=15000,
            retry_options=types.HttpRetryOptions(attempts=3, initial_delay=0.5, max_delay=3),
        ),
    )
    model = s.gemini_model or 'gemini-3.1-flash-lite'
    try:
        response = client.models.generate_content(
            model=model,
            contents=[types.Content(role='user', parts=[
                types.Part(text=(
                    'A customer of a Bangladeshi religious/puja goods store sent this photo. '
                    'In a few words, describe the product or item shown, as a short search '
                    'phrase a customer would type to look for it (e.g. "লাল শাড়ি", "brass ganesh idol"). '
                    'Reply with ONLY the search phrase, nothing else.'
                )),
                types.Part(inline_data=types.Blob(mime_type=mime_type, data=image_bytes)),
            ])],
            config=types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_budget=0)),
        )
        return (response.text or '').strip()
    except Exception as e:
        logger.error(f'describe_image_for_search error: {e}', exc_info=True)
        return ''


def answer(message: str, history: list[dict] | None = None, incoming_pending_order: dict | None = None) -> dict:
    """Runs the manual tool-calling loop against Gemini, scoped to product/pricing/
    discount/delivery/referral/cashback/blog data pulled live from the DB. Every
    function call the model makes is dispatched here, never executed by Gemini itself.

    incoming_pending_order: the last order preview the frontend showed the customer
    (echoed back on every request). Used as the trusted, already-resolved source of
    truth if the model calls create_order — never re-derived from the model's own
    text guess — and also carried forward as the returned pending_order when this
    turn doesn't touch the order at all, so the Confirm button doesn't vanish just
    because the customer asked an unrelated question in between.

    Returns {'reply': str, 'products': [...], 'pending_order': {...} | None}. Products
    shown to the customer are collected from the actual search_products tool results
    (not parsed out of the model's text), so the image/price/url the frontend renders
    is always real data, never something the model could hallucinate."""
    s = SiteSetting.get()
    if not s.gemini_api_key:
        raise RuntimeError('Gemini API key is not configured')

    # The SDK does NOT retry anything by default (HttpRetryOptions=None means
    # exactly one attempt, no exceptions) — a bare 429/503 blip from Gemini
    # otherwise surfaces immediately as the generic "can't help right now"
    # message to the customer. 400s (bad request — a real bug, not a
    # transient issue) are correctly excluded from the SDK's retryable set,
    # so this only ever retries genuinely transient failures.
    client = genai.Client(
        api_key=s.gemini_api_key,
        http_options=types.HttpOptions(
            timeout=15000,
            retry_options=types.HttpRetryOptions(attempts=3, initial_delay=0.5, max_delay=3),
        ),
    )
    model = s.gemini_model or 'gemini-3.1-flash-lite'

    # Gemini requires contents to strictly alternate user/model — but the
    # frontend sometimes appends two 'model' turns in a row with no 'user'
    # turn between them (e.g. the real reply, then a synthetic "Confirmed:
    # ... added to the order" status message after a checkbox-based pick —
    # see SupportChatWidget.tsx's handleOrderSelectedProducts). Sent as-is,
    # that produced a 400 INVALID_ARGUMENT from the API — and since history
    # always includes everything before, the broken turn poisoned every
    # subsequent message in that session, not just the one that caused it.
    # Merging consecutive same-role turns into one (newline-joined) keeps
    # all the text while guaranteeing valid alternation no matter what shape
    # the frontend's history is in.
    contents: list[types.Content] = []
    for turn in (history or [])[-_MAX_HISTORY_TURNS:]:
        role = 'model' if turn.get('role') == 'model' else 'user'
        text = str(turn.get('text', ''))[:2000]
        if not text:
            continue
        if contents and contents[-1].role == role:
            contents[-1].parts[0].text += '\n' + text
        else:
            contents.append(types.Content(role=role, parts=[types.Part(text=text)]))
    if contents and contents[-1].role == 'user':
        contents[-1].parts[0].text += '\n' + message[:2000]
    else:
        contents.append(types.Content(role='user', parts=[types.Part(text=message[:2000])]))

    function_declarations = list(_FUNCTION_DECLARATIONS)
    system_instruction = _SYSTEM_INSTRUCTION_BASE
    if s.ai_ordering_enabled:
        function_declarations.append(_PROPOSE_ORDER_DECLARATION)
        function_declarations.append(_ADD_ORDER_ITEM_DECLARATION)
        function_declarations.append(_REMOVE_ORDER_ITEM_DECLARATION)
        function_declarations.append(_SHOW_ORDER_SUMMARY_DECLARATION)
        function_declarations.append(_CREATE_ORDER_DECLARATION)
        system_instruction += _ORDERING_INSTRUCTION

    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        tools=[types.Tool(function_declarations=function_declarations)],
        # These are quick lookups/tool calls, not deep multi-step reasoning —
        # extended "thinking" was adding several extra seconds per call for
        # no real quality gain here (measured ~7s -> ~3s on the same real
        # question with it off), and a support chat needs to feel instant.
        thinking_config=types.ThinkingConfig(thinking_budget=0),
    )

    # Full prompt visibility, on request — everything sent to Gemini for this
    # turn: the fixed system instruction, the trimmed conversation history,
    # and the new message.
    logger.info(
        'Support chat prompt | system_instruction=%r | history=%s | message=%r',
        system_instruction,
        [{'role': t.get('role'), 'text': str(t.get('text', ''))[:2000]} for t in (history or [])[-_MAX_HISTORY_TURNS:]],
        message[:2000],
    )

    call_log: list[str] = []
    # Tool calls already made this turn. The model sometimes repeats the
    # exact same call (seen with an ambiguous name: the same add_order_item
    # again and again) until the loop limit, and the customer then got the
    # generic "having trouble" message instead of an answer.
    seen_calls: set[str] = set()
    # On the last round tools are switched off, so the model has to answer
    # with what it already has rather than run out of rounds.
    final_config = types.GenerateContentConfig(
        system_instruction=config.system_instruction,
        tools=config.tools,
        thinking_config=config.thinking_config,
        tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode='NONE')),
    )
    shown_products: list[dict] = []
    seen_urls: set[str] = set()
    pending_order = incoming_pending_order
    candidates: list[dict] = []
    order_updated = False

    for i in range(_MAX_TOOL_LOOPS):
        last_round = i == _MAX_TOOL_LOOPS - 1
        response = client.models.generate_content(
            model=model, contents=contents, config=final_config if last_round else config,
        )
        calls = None if last_round else response.function_calls
        if not calls:
            if call_log:
                logger.info(f'Support chat resolved after {i} tool call(s): {call_log}')
            logger.info('Support chat final reply: %r', response.text or '')
            # Suppress the raw search_products carousel ONLY on a turn where
            # an order tool actually ran (order_updated) — the order card
            # itself is the single source of truth then, and a search made
            # purely to internally resolve one item (e.g. checking crown
            # color variants) would otherwise show products the reply text
            # isn't actually talking about. Gating on pending_order truthiness
            # instead of order_updated was too broad: it also hid genuine,
            # unrelated browsing (e.g. "show me some flutes") on any later
            # turn just because an order happened to still be in progress.
            products = [] if order_updated else shown_products
            return {
                'reply': response.text or '', 'products': products,
                'pending_order': pending_order, 'candidates': candidates,
                'order_updated': order_updated,
            }

        call_log.extend(f'{fc.name}({fc.args})' for fc in calls)
        contents.append(response.candidates[0].content)

        response_parts = []
        for fc in calls:
            signature = f'{fc.name}:{json.dumps(dict(fc.args or {}), sort_keys=True, ensure_ascii=False, default=str)}'
            if signature in seen_calls:
                response_parts.append(types.Part.from_function_response(name=fc.name, response={
                    'error': 'You already made this exact call in this turn and its result is above. '
                             'Do not call it again: reply to the customer now with what you have '
                             '(if options were shown, ask them to pick one).',
                }))
                continue
            seen_calls.add(signature)
            handler = _TOOL_DISPATCH.get(fc.name)
            call_args = dict(fc.args or {})
            if fc.name in ('propose_order', 'add_order_item', 'remove_order_item', 'show_order_summary'):
                # Use the LIVE pending_order (not the frozen snapshot from the
                # start of this request) so these still work correctly if the
                # model chains propose_order then add/remove_order_item
                # within the same turn, not just across separate messages.
                # propose_order included so it can defensively merge instead
                # of replacing — see _propose_order's own docstring.
                call_args['current_order'] = pending_order
            if fc.name == 'create_order' and incoming_pending_order:
                if incoming_pending_order.get('items'):
                    # Trust the exact products the customer already saw and
                    # agreed to (echoed back by the frontend) over the model's
                    # own text guess at what "the necklace" or similar refers
                    # to now.
                    call_args['pending_items'] = incoming_pending_order['items']
                # Same reasoning for the delivery details: place the order
                # against exactly what was shown in the last preview the
                # customer confirmed, not a value the model re-typed from
                # memory that could have drifted.
                for field in ('customer_name', 'phone', 'address', 'district'):
                    if incoming_pending_order.get(field):
                        call_args[field] = incoming_pending_order[field]
            try:
                result = handler(**call_args) if handler else {'error': f'Unknown tool: {fc.name}'}
            except Exception as e:
                logger.error(f'Support chat tool error ({fc.name}): {e}', exc_info=True)
                result = {'error': str(e)}
            logger.info('Support chat tool call | name=%s | args=%r | result=%r', fc.name, fc.args, result)
            if fc.name in ('search_products', 'get_current_discounts') and isinstance(result, dict):
                # Replace, not accumulate — when the model searches once
                # broadly, isn't satisfied, and searches again with a more
                # precise query (observed: "গোপালের" matching dozens of
                # generic products, then refined to "গোপালের বেড"), the
                # earlier, now-irrelevant search's noise was otherwise left
                # sitting in the carousel right alongside the real answer,
                # showing products the final reply text isn't even about.
                seen_urls = set()
                shown_products = []
                for prod in result.get('products', []):
                    if prod.get('variants'):
                        # One row per color/size, each with its own photo,
                        # price and stock — the reply text names every option,
                        # so the list must show every option too (it showed
                        # one row for the whole product before).
                        shown_products.extend(_variant_rows(prod))
                        continue
                    image_url = prod.get('image_url')
                    # Only skip a product when it's a REPEAT of an image
                    # already shown (e.g. several variants sharing one
                    # photo) — a product with no image at all (image_url
                    # falsy) must still be shown, just without a photo.
                    # Previously `if image_url and image_url not in
                    # seen_urls` silently dropped every imageless product
                    # from the carousel entirely, even though the search
                    # itself found it correctly — e.g. "পিতলের আর কী আছে"
                    # (what else in brass) only showing the handful of
                    # brass products that happen to have a photo uploaded.
                    if image_url and image_url in seen_urls:
                        continue
                    if image_url:
                        seen_urls.add(image_url)
                    shown_products.append(prod)
            if fc.name in ('propose_order', 'add_order_item', 'remove_order_item', 'show_order_summary') \
                    and isinstance(result, dict) and 'error' not in result:
                pending_order = result
                candidates = []
                # Distinct from "pending_order carried forward unchanged" —
                # this specifically means an order tool actually ran THIS
                # turn, so the frontend should draw the card even if the
                # resulting order is identical to before (e.g. the customer
                # just asked to see it again via show_order_summary).
                order_updated = True
            if fc.name in ('propose_order', 'add_order_item', 'remove_order_item', 'create_order') \
                    and isinstance(result, dict) and result.get('candidates'):
                # An ambiguous product name — surfaced as clickable options
                # instead of making the customer retype the exact name.
                candidates = result['candidates']
            if fc.name == 'create_order' and isinstance(result, dict) and result.get('success'):
                # A real order was just placed — the earlier preview no longer
                # reflects reality (it hasn't been ordered yet), so drop it
                # rather than showing a stale "Confirm" button for an order
                # that's already been created.
                pending_order = None
                candidates = []
            response_parts.append(types.Part.from_function_response(name=fc.name, response=_for_model(fc.name, result)))
        contents.append(types.Content(role='user', parts=response_parts))

    logger.warning(f'Support chat hit max tool-call loops without a final answer. Calls made: {call_log}')
    return {
        'reply': "Sorry, I'm having trouble answering that right now — please try again or contact support.",
        'products': shown_products,
        'pending_order': pending_order,
        'candidates': candidates,
        'order_updated': order_updated,
    }
