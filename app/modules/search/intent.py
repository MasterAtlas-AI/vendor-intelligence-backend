"""Query understanding: turn "API 610 BB2 pumps for FPSO in Norway" into taxonomy codes, standards, countries and the
remaining keywords.

The local parser is instant and free: it reuses the PDF importer's phrase matcher over the taxonomy (names and
synonyms). The AI parser copes with free-form wording ("big barrel pumps for seawater injection offshore") and may only
return codes that exist; anything else it suggests is dropped.
"""

import re

from app.ai.prompts import DATA_RULE, Prompt, register
from app.ai.service import AiService, CallContext
from app.discovery.classify import _phrase_index, taxonomy_text
from app.domain.normalization import normalize_country
from app.modules.imports.importer import Taxonomy
from app.modules.imports.pdf_extract import label_variants, tokens
from app.modules.search.schemas import SearchIntent

STANDARD = re.compile(
    r"\b(API|ISO|ASME|ANSI|NORSOK|IEC|IECEx|ATEX|NFPA|EN|DNV|DNVGL|ABS|PED|TEMA|NACE|BS|DIN|IEEE|UL)"
    r"[\s-]?(\d[\w.:/-]*|[A-Z]{1,3}-?\d[\w.:/-]*)",
    re.IGNORECASE,
)
# Kinds as named in Taxonomy.labels -> SearchIntent fields.
FIELDS = {
    "equipment": "equipment_categories",
    "services": "service_categories",
    "industries": "industries",
    "certifications": "certifications",
}
INDUSTRY_WORDS = re.compile(r"\b(offshore)\b", re.IGNORECASE)
STOPWORDS = {"for", "the", "and", "with", "in", "of", "a", "an", "to", "on", "or", "from", "suppliers", "supplier",
             "vendors", "vendor", "manufacturers", "manufacturer", "companies", "company", "find", "show", "me",
             "who", "make", "makes", "suitable", "based", "located",
             # question words: who/what is asked for, not what it is (approval and the AVL are read separately)
             "which", "what", "where", "our", "we", "us", "my", "is", "are", "do", "does", "have", "has", "any", "all",
             "list", "give", "get", "need", "looking", "please", "by", "approved", "avl", "used", "that", "can",
             "best", "top", "good", "available", "provide", "provides", "supply", "supplies"}  # fmt: skip

PARSE = register(
    Prompt(
        name="search_parse",
        version=1,
        reasoning_effort="low",
        instructions=f"""You turn a procurement search query for industrial vendors into structured filters.
- Use only codes from the taxonomy given; pick the most specific code that the query clearly asks for, and nothing
  the query doesn't ask for.
- standards: engineering standards named or clearly implied (e.g. "API 610", "NORSOK M-650").
- countries: ISO 3166 alpha-2 codes for countries the query names as vendor locations.
- keywords: the important words not captured by the codes (materials, sizes, applications), else empty.
{DATA_RULE}""",
        template="Taxonomy (kind / code: name):\n{taxonomy}\n\nQuery:\n{query}",
    )
)


def _deepest(codes: set[str]) -> list[str]:
    """Drops codes whose descendant was also found ("pumps" and "pumps.centrifugal.api610.bb2" -> just the latter)."""
    return sorted(c for c in codes if not any(o != c and o.startswith(c + ".") for o in codes))


# Class-society acronyms as people write them, for the type approvals in the taxonomy ("ABS" -> ABS_TA).
CLASS_SOCIETIES = {"abs": "ABS", "dnv": "DNV", "dnvgl": "DNV", "lr": "LR", "lloyds": "LR", "bv": "BV",
                   "bureau veritas": "BV", "ccs": "CCS", "nk": "NK", "classnk": "NK", "kr": "KR", "irs": "IRS",
                   "rina": "RINA"}  # fmt: skip


def _class_approvals(query: str, tax: Taxonomy) -> list[tuple[str, int, int]]:
    """Type approvals of a class society named in the query ("approved by ABS" -> ABS type approval)."""
    out: list[tuple[str, int, int]] = []
    for m in re.finditer(
        r"\b(abs|dnv(?:\s?gl)?|lloyds|lr|bv|bureau veritas|ccs|classnk|nk|kr|irs|rina)\b", query, re.I
    ):
        society = CLASS_SOCIETIES.get(
            re.sub(r"\s+", "", m.group(1).lower()).replace("bureauveritas", "bureau veritas")
        )
        code = f"{society}_TA"
        if society and ("certifications", code) in tax.ids:
            out.append((code, m.start(), m.end()))
    return out


def _query_equipment(query: str, tax: Taxonomy) -> tuple[set[str], list[tuple[int, int]]]:
    """Equipment in a short search query the phrase matcher passes over, because it is tuned for long documents:
    a one-word name ("pump manufacturers in Norway" -> Pumps), and a phrase shared by several categories when the
    query's equipment word settles it ("seawater lift pumps": the pump category, not the cooling-water system)."""
    toks = tokens(query)
    words = [t for t, _ in toks]
    single: dict[str, set[str]] = {}
    phrases: dict[tuple[str, ...], set[str]] = {}
    for code, names in tax.labels.get("equipment", []):
        for name in names:
            for variant in label_variants(name):
                key = tuple(t for t, _ in tokens(variant))
                if len(key) == 1 and key[0].isalpha() and len(key[0]) >= 4:
                    single.setdefault(key[0], set()).add(code)
                elif len(key) >= 2:
                    phrases.setdefault(key, set()).add(code)
    roots = {next(iter(codes)).split(".")[0] for w, codes in single.items() if w in words and len(codes) == 1}
    found: set[str] = set()
    spans: list[tuple[int, int]] = []
    for i in range(len(toks)):
        for key, codes in phrases.items():
            if len(codes) > 1 and tuple(words[i : i + len(key)]) == key:
                settled = {c for c in codes if c.split(".")[0] in roots}
                if len(settled) == 1:
                    found |= settled
                    end = toks[i + len(key)][1] if i + len(key) < len(toks) else len(query)
                    spans.append((toks[i][1], end))
    if not found:
        for i, (w, start) in enumerate(toks):
            codes = single.get(w, set())
            if len(codes) == 1:
                found |= codes
                spans.append((start, toks[i + 1][1] if i + 1 < len(toks) else len(query)))
    return found, spans


def parse_local(query: str, tax: Taxonomy) -> SearchIntent:
    found: dict[str, set[str]] = {k: set() for k in FIELDS}
    spans: list[tuple[int, int]] = []
    for kind, code, start, end in _phrase_index(tax).find(query):
        if kind in found:
            found[kind].add(code)
            spans.append((start, end))
    standards = []
    for m in STANDARD.finditer(query):
        standards.append(f"{m.group(1).upper()} {m.group(2).upper()}")
        spans.append(m.span())
    countries: list[str] = []
    country_words: set[str] = set()
    words = re.findall(r"[A-Za-z][A-Za-z.'-]*", query)
    if words:
        # Whole multi-word names first ("United Arab Emirates"), then single words; two-letter codes only in capitals.
        for size in (3, 2, 1):
            for i in range(len(words) - size + 1):
                phrase = " ".join(words[i : i + size])
                if len(phrase) > 3 and (iso := normalize_country(phrase)):
                    country_words.update(w.lower() for w in words[i : i + size])
                    if iso not in countries:
                        countries.append(iso)
    countries += [
        w for w in re.findall(r"\b[A-Z]{2}\b", query) if normalize_country(w) and w not in countries
    ]
    if not found["equipment"]:
        codes, extra = _query_equipment(query, tax)
        found["equipment"] |= codes
        spans += extra
    # Industry words too generic for the phrase index ("Offshore" as a lone label) but clear in a search query.
    for m in INDUSTRY_WORDS.finditer(query):
        code = m.group(1).lower()
        if ("industries", code) in tax.ids:
            found["industries"].add(code)
            spans.append(m.span())
    for code, start, end in _class_approvals(query, tax):
        found["certifications"].add(code)
        spans.append((start, end))
    # Blank out what was recognised rather than cutting it out: spans can overlap ("API 610" inside "API 610 BB2
    # pumps"), and cutting one shifts the text under the next, eating letters of the words after it.
    chars = list(query)
    for start, end in spans:
        chars[start:end] = " " * (end - start)
    left = "".join(chars)
    keywords = " ".join(
        w
        for w in re.findall(r"[\w.+-]+", left)
        if w.lower() not in STOPWORDS and w.lower() not in country_words and len(w) > 1
    )
    return SearchIntent(
        **{FIELDS[k]: _deepest(v) for k, v in found.items()},
        standards=list(dict.fromkeys(standards)),
        countries=countries,
        keywords=keywords,
    )


def clean(intent: SearchIntent, tax: Taxonomy) -> SearchIntent:
    """Keeps only codes that exist (the AI, or a user editing chips, may send others) and valid countries."""
    kinds = {v: k for k, v in FIELDS.items()}
    values: dict[str, list[str]] = {}
    for field, kind in kinds.items():
        values[field] = _deepest({c for c in getattr(intent, field) if (kind, c) in tax.ids})[:10]
    countries = [c for c in (normalize_country(x) for x in intent.countries) if c]
    return SearchIntent(
        **values,
        standards=[s.strip()[:40] for s in intent.standards if s.strip()][:10],
        countries=list(dict.fromkeys(countries))[:20],
        keywords=intent.keywords.strip()[:300],
    )


async def parse_ai(query: str, tax: Taxonomy, ai: AiService, call: CallContext) -> SearchIntent:
    result = await ai.run(PARSE, SearchIntent, call, taxonomy=taxonomy_text(tax), query=query)
    return clean(result.output, tax)


RERANK = register(
    Prompt(
        name="search_rerank",
        version=1,
        reasoning_effort="low",
        instructions=f"""You are a procurement engineer judging vendor search results for industrial equipment and
services. For each vendor record, rate how well it fits the query technically (0 = unrelated, 10 = exact fit),
using only what the record says, and give a one-line reason a buyer would find useful (max 20 words).
Return every ref exactly once.
{DATA_RULE}""",
        template="Query:\n{query}\n\nVendor records:\n{records}",
    )
)
