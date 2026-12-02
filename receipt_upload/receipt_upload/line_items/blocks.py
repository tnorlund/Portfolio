"""Item-block segmentation over the ITEMS zone (Phase D.6a).

Blocks are the section problem one level down: contiguous runs of OCR lines
forming one purchased item (SKU / description / qty / discount / annotation
members, exactly one price-carrier line). This module decodes at the OCR
LINE level, not the visual-band level, deliberately: the Home Depot failure
included a description line band-merging into a neighbouring SKU line, and
line-level decode sidesteps banding entirely.

Stage 1 (this commit): derive supervised block labels from the golden
fixtures. The hand-labeled ``line_ids`` on every golden item are free
segmentation labels; the item's ``price`` identifies which member line
carries it. These labels train the decoder's priors and evaluate it.

Roles:
  PRICE   -- the line carrying the item's extended total
  MEMBER  -- any other line inside an item's line_ids (SKU, description,
             qty, refund-note, ...)
  OUTSIDE -- zone lines belonging to no item (headers, stray annotations)
Discount items keep the same roles with ``is_discount`` carried on the
block, mirroring the golden truth.

Prior art: receipt_agent's item_line_grammar (feat/item-grammar-refine)
learns per-merchant item-row templates for synthesis from the same kind of
labels -- shape templatization and label-derived column medians. It never
segments; the concepts transfer, the code does not (it reads synth-batch
exports).
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from receipt_dynamo.amounts import (
    looks_like_receipt_amount,
    parse_receipt_amount,
)

__all__ = [
    "attach_printed_quantities",
    "derive_block_labels",
    "filter_summary_figure_items",
    "templatize",
]


def templatize(text: str) -> str:
    """Digit-collapsed shape of a line ("MAX REFUND VALUE $ #.#")."""
    t = re.sub(r"\s+", " ", (text or "").strip().upper())
    return re.sub(r"\d+", "#", t)


def _money(v: Any) -> float | None:
    if v is None:
        return None
    t = str(v).replace("$", "").replace(",", "").strip()
    neg = t.startswith("-") or (t.startswith("(") and t.endswith(")"))
    t = t.strip("()").lstrip("-")
    try:
        val = float(t)
    except ValueError:
        return None
    return -val if neg else val


def _line_amounts(words: list[dict]) -> list[float]:
    # Local import for the same reason every other geometry reference in
    # this module is local: geometry pulls in blocks from extract_items.
    from receipt_upload.line_items.geometry import strip_tax_flag

    out = []
    for w in words:
        t = w["text"]
        if t.endswith(")") and "(" not in t:
            continue  # OCR carcass ("80.00)" from "@0.00)"), never a price
        # OCR fuses trailing taxability flags onto amounts ("0.38N",
        # "0.20N" on Home Depot fee lines). One shared rule with
        # parse_band -- this used to strip any trailing [A-Z], which
        # scored Home Depot's "BERNZOMATIC MAP-PRO FUEL 14.10Z" (a 14.1-oz
        # product SIZE) as a $14.10 price band.
        t = strip_tax_flag(t)
        if looks_like_receipt_amount(t) and re.search(r"\d[.,]\d{2}(?!\d)", t):
            v = parse_receipt_amount(t)
            if v is not None:
                out.append(v)
    return out


def derive_block_labels(golden_receipt: dict, ocr_receipt: dict) -> list[dict]:
    """Per-line role labels for one golden receipt.

    Returns one record per zone line: {line_id, text, template, role,
    block_index (or None), is_discount}. ``role`` is PRICE / MEMBER /
    OUTSIDE. A PRICE line is the member line whose parsed amounts include
    the item's price; when several member lines carry it (SKU-row echo
    layouts), the LAST in reading order wins, matching how receipts print
    the extended total after the metadata.
    """
    words_by_line: dict[int, list[dict]] = defaultdict(list)
    for w in ocr_receipt["words"]:
        words_by_line[w["line_id"]].append(w)
    for ws in words_by_line.values():
        ws.sort(key=lambda w: w["x"])
    # reading order: larger y_mid is higher on the receipt
    line_order = sorted(
        words_by_line,
        key=lambda lid: -(
            sum(w["y_mid"] for w in words_by_line[lid])
            / len(words_by_line[lid])
        ),
    )
    rank = {lid: i for i, lid in enumerate(line_order)}

    role: dict[int, str] = {}
    block_of: dict[int, int] = {}
    discount: dict[int, bool] = {}
    for b_idx, item in enumerate(golden_receipt["true_items"]):
        lids = [lid for lid in (item.get("line_ids") or []) if lid in rank]
        if not lids:
            continue
        target = _money(item.get("price"))
        carriers = [
            lid
            for lid in lids
            if target is not None
            and any(
                abs(a - target) < 0.005
                for a in _line_amounts(words_by_line[lid])
            )
        ]
        price_line = (
            max(carriers, key=lambda lid: rank[lid]) if carriers else None
        )
        for lid in lids:
            role[lid] = "PRICE" if lid == price_line else "MEMBER"
            block_of[lid] = b_idx
            discount[lid] = bool(item.get("is_discount"))

    zone = set(ocr_receipt["items_line_ids"])
    out = []
    for lid in line_order:
        if lid not in zone:
            continue
        text = " ".join(w["text"] for w in words_by_line[lid])
        out.append(
            {
                "line_id": lid,
                "text": text,
                "template": templatize(text),
                "role": role.get(lid, "OUTSIDE"),
                "block_index": block_of.get(lid),
                "is_discount": discount.get(lid, False),
            }
        )
    return out


def build_role_priors(labeled: list[list[dict]]) -> dict:
    """Template -> role frequency table from derived labels.

    ``labeled`` is a list of per-receipt outputs of derive_block_labels.
    Templates are digit-collapsed shapes, so "MAX REFUND VALUE $ #.#"
    learned on one receipt applies to every other receipt printing it.
    """
    from collections import Counter as _C

    table: dict[str, Any] = {}
    counts: dict[str, _C] = {}
    for rows in labeled:
        for r in rows:
            counts.setdefault(r["template"], _C())[r["role"]] += 1
    for tpl, c in counts.items():
        total = sum(c.values())
        role, n = c.most_common(1)[0]
        table[tpl] = {"role": role, "support": total, "purity": n / total}
    return table


def decode_blocks(ocr_receipt: dict, priors: dict) -> list[dict]:
    """Segment the ITEMS zone into item blocks and emit items.

    Role per line: the learned template table when it has seen the shape
    (purity >= 0.75, support >= 2), else structural fallback -- a line
    whose amounts reach the zone's right-most amount column is PRICE, an
    alpha-bearing line is MEMBER, else OUTSIDE. Blocks: each PRICE line
    seeds a block; MEMBER lines attach to the nearer adjacent PRICE line
    in reading order, with the receipt-wide orientation rule from
    extract_items reused for ties. The item's name prefers alpha-rich
    member text over SKU-heavy text; price is the PRICE line's rightmost
    amount.
    """
    words_by_line: dict[int, list[dict]] = defaultdict(list)
    for w in ocr_receipt["words"]:
        words_by_line[w["line_id"]].append(w)
    for ws in words_by_line.values():
        ws.sort(key=lambda w: w["x"])
    zone = set(ocr_receipt["items_line_ids"])
    line_order = sorted(
        (lid for lid in words_by_line if lid in zone),
        key=lambda lid: -(
            sum(w["y_mid"] for w in words_by_line[lid])
            / len(words_by_line[lid])
        ),
    )
    if not line_order:
        return []

    # zone price column = right-most x of any amount word, minus tolerance
    amt_x = []
    for lid in line_order:
        for w in words_by_line[lid]:
            t = w["text"]
            if re.fullmatch(r"\$?\d[\d.,]*\d[A-Z]", t):
                t = t[:-1]
            if looks_like_receipt_amount(t) and re.search(
                r"\d[.,]\d{2}(?!\d)", t
            ):
                amt_x.append(w["x"])
    col_x = max(amt_x) if amt_x else None

    lines = []
    for lid in line_order:
        ws = words_by_line[lid]
        text = " ".join(w["text"] for w in ws)
        tpl = templatize(text)
        amounts = _line_amounts(ws)
        prior = priors.get(tpl)
        if prior and prior["purity"] >= 0.75 and prior["support"] >= 2:
            role = prior["role"]
        elif (
            amounts
            and col_x is not None
            and any(
                abs(w["x"] - col_x) < 0.15 for w in ws if _line_amounts([w])
            )
        ):
            role = "PRICE"
        elif re.search(r"[A-Za-z]{3,}", text):
            role = "MEMBER"
        else:
            role = "MEMBER" if amounts else "OUTSIDE"
        lines.append(
            {
                "line_id": lid,
                "text": text,
                "template": tpl,
                "role": role,
                "amounts": amounts,
            }
        )

    price_idx = [i for i, l in enumerate(lines) if l["role"] == "PRICE"]
    if not price_idx:
        return []
    # attach members to the nearer adjacent PRICE line (index distance in
    # reading order; ties go up, matching how metadata precedes totals)
    blocks: dict[int, list[int]] = {p: [] for p in price_idx}
    for i, l in enumerate(lines):
        if l["role"] != "MEMBER":
            continue
        prev_p = max((p for p in price_idx if p < i), default=None)
        next_p = min((p for p in price_idx if p > i), default=None)
        if prev_p is None and next_p is None:
            continue
        if prev_p is None:
            blocks[next_p].append(i)
        elif next_p is None:
            blocks[prev_p].append(i)
        else:
            blocks[prev_p if (i - prev_p) <= (next_p - i) else next_p].append(
                i
            )

    # Hybrid emit (composition rule): the decoder decided GROUPING only.
    # Per-line parsing/naming is parse_band, the mature component -- v1
    # rebuilt naming and regressed every single-row format while fixing
    # the multi-row ones. Member text replaces the parsed name only when
    # the PRICE line's own name is missing or SKU-dominated.
    from receipt_upload.line_items.geometry import parse_band

    def _sku_dominated(name: str) -> bool:
        stripped = re.sub(r"\d{4,}", " ", name or "")
        toks = re.findall(r"[A-Za-z]{2,}", stripped)
        return len(toks) < 2

    items = []
    # Emission order matches the banded implementation (ascending y,
    # bottom of the receipt first): item order is a pinned guarantee --
    # backfill derives item_index from list position, and the echo-dedup
    # fixture asserts positional semantics.
    for p in reversed(price_idx):
        pl = lines[p]
        parsed = parse_band(list(words_by_line[pl["line_id"]]))
        if parsed is None or parsed.get("price") is None:
            continue
        member_ids = [lines[i]["line_id"] for i in blocks[p]]
        # qty metadata on a member line ("2@7.97") explains this price
        if parsed.get("quantity") is None:
            for i in blocks[p]:
                mp = parse_band(list(words_by_line[lines[i]["line_id"]]))
                if (
                    mp
                    and mp.get("quantity") is not None
                    and mp.get("unit_price") is not None
                    and abs(
                        mp["quantity"] * mp["unit_price"] - parsed["price"]
                    )
                    <= 0.02
                ):
                    parsed["quantity"] = mp["quantity"]
                    parsed["unit_price"] = mp["unit_price"]
                    break
        if _sku_dominated(parsed.get("name") or ""):
            cands = []
            for i in blocks[p]:
                t = lines[i]["text"]
                if _sku_dominated(t):
                    continue
                cands.append((len(t), t))
            if cands:
                parsed["name"] = max(cands)[1].strip()
        parsed["line_ids"] = sorted({pl["line_id"], *member_ids})
        items.append(parsed)
    return items


def _join_price_fragment_pair(left: str, right: str) -> str | None:
    """Join two OCR tokens into a two-decimal amount, or None.

    Shapes: ``5.``+``79`` / ``5,``+``90`` (digits plus a separator, then
    two cents digits) and ``5``+``.99`` (bare dollars then a leading-dot
    cents token). ``)`` is not a decimal; ``5``+``1.``+``99`` is not a
    special case -- ``1.``+``99`` may join to 1.99, and the receipt-level
    gate in ``extract_items`` must reject that unless the printed total
    then matches exactly.
    """
    # ASCII digit classes: ``\d`` also matches fullwidth / Arabic-Indic
    # digits, which the amount parser then deletes.
    if re.fullmatch(r"\$?[0-9]{1,4}[.,]", left) and re.fullmatch(
        r"[0-9]{2}", right
    ):
        return left.replace(",", ".") + right
    if re.fullmatch(r"\$?[0-9]{1,4}", left) and re.fullmatch(
        r"\.[0-9]{2}", right
    ):
        return left + right
    return None


def merge_price_fragments(words: list[dict]) -> list[dict]:
    """Concatenate OCR-shattered price fragments within a band.

    Vision splits some prices into adjacent tokens -- "1." + "99" for 1.99
    (Costco), "5," + "90" (comma for period), "5" + ".99" (bare dollars
    then a cents token). Textract read the same pixels whole, which is a
    large part of its 90% vs our 85% recall. Merge an x-adjacent pair
    when the tokens form one of those shapes and the gap is under 0.08,
    yielding a valid amount. Digit MISREADS (4.89 read as 1.89) are left
    alone: no geometry can recover a digit OCR never produced -- that
    class is the re-OCR trigger's job.

    Ungated use in ``_zone_bands`` is forbidden: Costco ``5,``+``90``
    becomes a plausible 5.90 against truth 5.99. ``extract_items`` trials
    this merge and keeps it only on an exact printed-total match.
    """
    if len(words) < 2:
        return words
    ws = sorted(words, key=lambda w: w["x"])
    out: list[dict] = []
    i = 0
    while i < len(ws):
        w = ws[i]
        if i + 1 < len(ws):
            nxt = ws[i + 1]
            gap = nxt["x"] - w["x"]
            joined = (
                _join_price_fragment_pair(w["text"], nxt["text"])
                if 0 <= gap < 0.08
                else None
            )
            if joined is not None:
                merged = dict(w)
                merged["text"] = joined
                out.append(merged)
                i += 2
                continue
        out.append(w)
        i += 1
    return out


# --- Gated price repair ----------------------------------------------------
# Everything below rewrites OCR text into a price, which is a guess. None
# of it runs in ``_zone_bands``; ``extract_items`` trials it tier by tier
# and keeps a tier only when the decode then equals the printed total to
# the cent AND every repaired word is the price of a counted item.
#
#   tier 0  the original pure join (``merge_price_fragments`` shapes)
#   tier 1  + a price printed with no leading zero: ".88T" -> "0.88T"
#   tier 2  + shattered flagged prices: "2."+"50F", "."+"88T"
#   tier 3  + the O->0 / Z->2 glyph repair: "Z."+"50F"
#
# CVS image 896da801 is the motivating receipt for tiers 1-3: it prints
# ".88T" / ".00T", and Vision shattered every price on the photograph.
PRICE_FRAGMENT_MAX_LEVEL = 3
PRICE_FRAGMENT_X_GAP = 0.08
# ASCII digits only. ``\d`` also matches fullwidth and Arabic-Indic
# digits, which the amount parser then deletes: ".８８T" restored to
# "0.８８T" parsed as 0.00.
_FLAG = r"(?:[TFNOAB]X?)?"
_FLAG_TOKEN_RE = re.compile(r"[TFNOAB]X?")
_LEADING_DOT_RE = re.compile(rf"(\$?)\.([0-9]{{2}})({_FLAG})")
_FLAGGED_CENTS_RE = re.compile(rf"[0-9]{{2}}{_FLAG}")
_DOLLARS_SEP_RE = re.compile(r"\$?[0-9]{1,4}[.,]")
_LONE_SEP_RE = re.compile(r"(\$?)[.,]")
# Vision's letter-for-digit confusions in a price: 896da801 read "2.50F"
# as "Z."+"50F" and ".00T" as "."+"OOT". Only the two observed pairs -- a
# wider table is a wider way to coincide with the total.
_GLYPH_DIGITS = str.maketrans("OoZz", "0022")
_GLYPH_LEFT_RE = re.compile(r"(\$?)([0-9OoZz]{0,2})[.,]")
_GLYPH_RIGHT_RE = re.compile(rf"([0-9OoZz]{{2}})({_FLAG})")


def _join_new_shape(
    left: str, right: str, level: int, at_band_end: bool
) -> str | None:
    """Tier 2 / tier 3 joins, band end only. See the tier table above."""
    if level < 2 or not at_band_end:
        return None
    if _DOLLARS_SEP_RE.fullmatch(left) and _FLAGGED_CENTS_RE.fullmatch(right):
        return left.replace(",", ".") + right
    lone = _LONE_SEP_RE.fullmatch(left)
    if lone and _FLAGGED_CENTS_RE.fullmatch(right):
        # the zero is written here so no other reader needs a rule for it
        return f"{lone.group(1)}0.{right}"
    if level < 3:
        return None
    lm = _GLYPH_LEFT_RE.fullmatch(left)
    rm = _GLYPH_RIGHT_RE.fullmatch(right)
    if not lm or not rm:
        return None
    dollars, cents = lm.group(2), rm.group(1)
    if dollars.upper() == "OZ" or cents.upper() == "OZ":
        return None  # a unit, not digits
    return (
        f"{lm.group(1)}{dollars.translate(_GLYPH_DIGITS) or '0'}."
        f"{cents.translate(_GLYPH_DIGITS)}{rm.group(2)}"
    )


def _row_context_allows_price(
    row: list[dict], start: int, col_x: float | None, supplies_dollars: bool
) -> bool:
    """Whether the tokens around a repaired price leave it a line price.

    ``row`` is the band x-sorted and ``start`` the index of the first
    price token. The repaired price must:

    * follow a product name, by the annotation-aware test the promo
      guard uses (``7UP``, ``WD-40`` and non-Latin names count; unit
      words do not). Price-like tokens -- signs, currency symbols,
      digits in any script, O/Z glyphs -- are stepped over BEFORE the
      anchor is chosen, so a U+2212 "-5" cannot pose as the name and
      hide itself from the checks below;
    * sit in the zone's price column when the zone has one. A stacked
      layout prints "BOLT ZINC .25" over its real 5.00: the .25 ends a
      named band and is still not a price;
    * not follow a sign token ("RETURNED GUM - .99" is a negative amount
      this cannot represent);
    * when the repair SUPPLIES the dollars -- a restored leading-dot
      token, a separator-only join ("." + "99T"), the free-row pass --
      have nothing between the name and the price that could be those
      dollars: a bare integer at any distance ("TOMATOES 5 .99",
      "TOMATOES 5 . 99T", "-5 .99T") or a glyph-confused one ("BLOOM Z
      .50F"). Failing to qualify for a join is not evidence that the
      cents are a whole price. A join that carries its own dollars
      ("2." + "50F") is exempt: "1ZZ 2. 50F" is a size and a price.
    """
    from receipt_upload.line_items.geometry import (
        PRICE_COLUMN_X_TOL,
        _ascii_upper,
        _is_monetary_prefix_token,
        _is_price_like_token,
        _is_sign_token,
        _token_names_a_product,
    )

    if col_x is not None and abs(row[start]["x"] - col_x) >= (
        PRICE_COLUMN_X_TOL
    ):
        return False
    name_at = None
    for i in range(start - 1, -1, -1):
        token = row[i]["text"]
        if _is_price_like_token(token):
            continue
        if _token_names_a_product(_ascii_upper(token)):
            name_at = i
            break
    if name_at is None:
        return False
    between = [w["text"] for w in row[name_at + 1 : start]]
    if any(_is_sign_token(t) for t in between):
        return False
    if supplies_dollars and any(_is_monetary_prefix_token(t) for t in between):
        return False
    return True


def repair_priceless_band(
    band: list[dict],
    level: int,
    col_x: float | None = None,
    zero_only: bool = False,
) -> tuple[list[dict], set[tuple[int, int]]]:
    """Trial-repair one band that has no line price.

    Returns the band's words (x-sorted, repaired words copied with new
    text) and the ``(line_id, word_id)`` keys of the repaired words, so
    the caller can check each repair became a counted item's price.

    Applied to every tier, original join included:

    * a discount row is never repaired -- "COUPON Z. 50F" would come
      back as a POSITIVE 2.50 discount, which the reconciliation leaves
      out of the sum it accepts;
    * a join directly after a sign token is refused;
    * a repair worth 0.00 is not made. The printed total cannot prove a
      free row, so those are handled separately (``zero_only``), after
      the receipt reconciles, and only with independent evidence: a
      taxability flag on the price, a product name, and the price
      column. "NET WEIGHT . OO" has no flag and stays unread.

    Tier 1-3 repairs additionally need ``_row_context_allows_price``,
    and are only read at the END of the band (separately tokenized flags
    may follow: "." "88" "T").
    """
    from receipt_upload.line_items.geometry import (
        DISCOUNT_WORD_RE,
        _is_sign_token,
    )

    row = sorted(band, key=lambda w: w["x"])
    if DISCOUNT_WORD_RE.search(" ".join(w["text"] for w in row).upper()):
        return row, set()
    end = len(row)
    while end > 0 and _FLAG_TOKEN_RE.fullmatch(row[end - 1]["text"]):
        end -= 1

    def accept(
        text: str, start: int, last: int, new_shape: bool, supplies: bool
    ) -> bool:
        # Every repaired text is "$?D*.DD" plus an optional flag, so the
        # ASCII digits and the dot are the whole value.
        value = float("".join(ch for ch in text if ch in "0123456789."))
        if start > 0 and _is_sign_token(row[start - 1]["text"]):
            return False
        is_zero = value < 0.005
        if is_zero != zero_only:
            return False
        if is_zero:
            fused = text[-1] in "TFNOABX"
            split = last + 1 < len(row) and bool(
                _FLAG_TOKEN_RE.fullmatch(row[last + 1]["text"])
            )
            if not (fused or split):
                return False
        if new_shape or is_zero:
            return _row_context_allows_price(
                row, start, col_x, supplies_dollars=supplies or is_zero
            )
        return True

    out: list[dict] = []
    repaired: set[tuple[int, int]] = set()
    i = 0
    while i < len(row):
        w = row[i]
        text: str | None = None
        span = 1
        if i + 1 < len(row) and 0 <= row[i + 1]["x"] - w["x"] < (
            PRICE_FRAGMENT_X_GAP
        ):
            nxt = row[i + 1]["text"]
            legacy = _join_price_fragment_pair(w["text"], nxt)
            joined = legacy or _join_new_shape(
                w["text"], nxt, level, at_band_end=i + 2 == end
            )
            if joined is not None and accept(
                joined,
                i,
                i + 1,
                new_shape=legacy is None,
                supplies=_LONE_SEP_RE.fullmatch(w["text"]) is not None,
            ):
                text, span = joined, 2
        if text is None and level >= 1 and i == end - 1:
            m = _LEADING_DOT_RE.fullmatch(w["text"])
            if m:
                restored = f"{m.group(1)}0.{m.group(2)}{m.group(3)}"
                if accept(restored, i, i, new_shape=True, supplies=True):
                    text = restored
        if text is None:
            out.append(w)
            i += 1
            continue
        fixed = dict(w)
        fixed["text"] = text
        out.append(fixed)
        repaired.add((w["line_id"], w["word_id"]))
        i += span
    return out, repaired


def should_reocr_items_zone(
    items: list[dict], printed_subtotal: float | None
) -> bool:
    """Reconciliation-triggered re-OCR decision (pure; wiring is the
    pipeline's REGIONAL_REOCR job).

    Fires when the decoded items exist but do not sum to the receipt's own
    printed subtotal beyond the reconcile tolerance -- the signature of
    digit-level OCR misreads (4.89 -> 1.89) that no downstream logic can
    recover. Deliberately does NOT fire on empty zones (nothing to
    re-read) or on match/near (re-OCR spends time to fix nothing; most
    receipts are already right). Known limit, verified on Twin Peaks: some
    glyphs are unreadable at any resolution; the caller must cap attempts.
    """
    if not items or printed_subtotal is None or printed_subtotal <= 0:
        return False
    total = sum(
        i["price"] for i in items if isinstance(i.get("price"), (int, float))
    )
    diff = abs(round(total, 2) - printed_subtotal)
    return diff > max(1.0, printed_subtotal * 0.10)


def _zone_bands(ocr_receipt: dict) -> list[dict]:
    """Deskewed visual bands over the zone, as decode units.

    Bands restore same-visual-row joining (name left, price right as two
    OCR lines) that line-level decode measurably lost -- In-N-Out /
    The Stand / Smith's / Target names went to 0-25% on lines and their
    layouts never let name meet price in one parse_band call.

    ``band_words`` also splits a glued two-row band (two right-column
    prices at distinct y) so each product reaches ``parse_band`` alone.
    """
    from receipt_upload.line_items.geometry import band_words

    zone = set(ocr_receipt["items_line_ids"])
    words = [w for w in ocr_receipt["words"] if w["line_id"] in zone]
    out = []
    for band in band_words(words):
        # merge_price_fragments is deliberately NOT applied here: run
        # unconditionally it manufactured a plausible-but-wrong 5.90 from
        # "5,"+"90" (truth 5.99 -- shattered AND digit-misread) and failed
        # Costco's precision floor. extract_items trials the merge after
        # constrain and keeps it only when the printed total then matches.
        text = " ".join(w["text"] for w in band)
        out.append(
            {
                "words": band,
                "line_ids": sorted({w["line_id"] for w in band}),
                "text": text,
                "template": templatize(text),
                "amounts": _line_amounts(band),
                "y": sum(w["y_mid"] for w in band) / len(band),
            }
        )
    out.sort(key=lambda b: -b["y"])  # reading order
    return out


def derive_band_labels(golden_receipt: dict, ocr_receipt: dict) -> list[dict]:
    """Band-granularity roles lifted from the line-level derivation."""
    line_roles = {
        r["line_id"]: r
        for r in derive_block_labels(golden_receipt, ocr_receipt)
    }
    out = []
    for b in _zone_bands(ocr_receipt):
        roles = [line_roles.get(lid) for lid in b["line_ids"]]
        roles = [r for r in roles if r]
        if any(r["role"] == "PRICE" for r in roles):
            role, blk = "PRICE", next(
                r["block_index"] for r in roles if r["role"] == "PRICE"
            )
        elif any(r["role"] == "MEMBER" for r in roles):
            role = "MEMBER"
            blk = next(
                r["block_index"] for r in roles if r["role"] == "MEMBER"
            )
        else:
            role, blk = "OUTSIDE", None
        out.append(
            {
                **{k: b[k] for k in ("text", "template")},
                "role": role,
                "block_index": blk,
            }
        )
    return out


def filter_summary_figure_items(
    items: list[dict], summary: dict | None
) -> list[dict]:
    """Drop non-product bands whose price equals a printed summary figure.

    Mode A/F of the failure-mode analysis: receipts that print their
    subtotal / tax / grand total INSIDE the ITEMS zone (Mob Museum's bare
    "57.90" == grand total; In-N-Out's "DRIVE-Thru Eat Out 14.50" order
    line == subtotal) emit that figure as an item and double the sum.

    Guards, all load-bearing:
      * Runs only when the receipt does NOT already reconcile -- a
        matching receipt is never touched, so the filter cannot lose a
        currently-matching receipt.
      * n_items >= 2: at least 2 other non-discount items must survive
        every drop. Single-item receipts legitimately have item price ==
        total (Barnes & Noble / CVS / Target / LA County in the report).
      * An UNNAMED band (no real name) matching subtotal / tax /
        grand_total is dropped only when the drop strictly improves the
        reconciliation delta.
      * A NAMED band may match only subtotal / grand_total (a product
        coincidentally priced at the tax amount must survive) and is
        dropped only when the remaining items then reconcile to a match
        -- the self-verifying "apply, then re-reconcile" rule.
    """
    from receipt_upload.line_items.geometry import _name_is_real

    if not summary or not items:
        return items

    def _f(key: str) -> float | None:
        v = summary.get(key)
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    subtotal, tax, grand = _f("subtotal"), _f("tax"), _f("grand_total")
    baseline = subtotal
    if baseline is None and grand is not None:
        baseline = grand - (tax or 0.0)
    if baseline is None or baseline <= 0:
        return items

    non_disc = [i for i in items if not i.get("is_discount")]
    cur = round(sum(i["price"] for i in non_disc), 2)
    tol = max(0.02, baseline * 0.01)
    if abs(cur - baseline) <= tol:
        return items  # already reconciles; never touch a match

    drop: set[int] = set()
    changed = True
    while changed:
        changed = False
        for idx, it in enumerate(items):
            if idx in drop or it.get("is_discount"):
                continue
            price = it.get("price")
            if not isinstance(price, (int, float)) or price <= 0:
                continue
            unnamed = not _name_is_real(it.get("name") or "")
            figures = [subtotal, grand] + ([tax] if unnamed else [])
            # 1% figure tolerance (same shape as reconcile's match band):
            # the printed figure itself carries OCR jitter -- Trader Joe's
            # 0e75127f prints "$16.41" for a summary total read as 16.47.
            if not any(
                f is not None and abs(price - f) <= max(0.02, f * 0.01)
                for f in figures
            ):
                continue
            new_diff = abs(round(cur - price, 2) - baseline)
            if len(non_disc) - len(drop) - 1 < 2:
                # Normally at least 2 other items must survive: a
                # single-item receipt legitimately has item price ==
                # total (Barnes & Noble / CVS / Target / LA County), and
                # dropping its one item would empty the receipt.
                #
                # The one exception is fully self-verifying: a band with
                # NO name text at all, whose removal leaves items that
                # all DO carry name text and that then reconcile EXACTLY.
                # That shape is a summary/tender amount the ITEMS
                # boundary swallowed -- CVS d04dea42 prints its
                # subtotal's amount one OCR line above the "SUBTOTAL"
                # label, and 2c9b770c its "20.00 20.00" tender pair below
                # a "TOTAL 20.00" the zone excluded. The protected
                # single-item case cannot reach it: that receipt's one
                # item is a named product, so it is never the candidate.
                #
                # "No name text" is deliberately stricter than the
                # _name_is_real test used above -- 2c9b770c's real item
                # is "RX #: ****2130000", which is not a real NAME but is
                # not a bare amount either, and it must be the survivor.
                survivors = [
                    it2
                    for j, it2 in enumerate(items)
                    if j != idx
                    and j not in drop
                    and not it2.get("is_discount")
                ]
                if not (
                    not (it.get("name") or "").strip()
                    and survivors
                    and all((s.get("name") or "").strip() for s in survivors)
                    and new_diff <= tol
                ):
                    continue
            if unnamed:
                ok = new_diff < abs(cur - baseline) - 0.005
            else:
                ok = new_diff <= tol
            if ok:
                drop.add(idx)
                cur = round(cur - price, 2)
                changed = True
    if not drop:
        return items
    return [it for i, it in enumerate(items) if i not in drop]


def attach_printed_quantities(
    items: list[dict],
    donors_for: dict[int, list[list[dict]]] | None = None,
) -> list[dict]:
    """Populate quantity / unit_price where the printed band proves them.

    STRICTLY ADDITIVE. Runs after the decode is finished and writes only
    ``quantity``, ``unit_price`` and ``qty_word_ids``; names, prices,
    line_ids, discount flags and the item count are never touched, so the
    reconciliation this decode feeds cannot move. That is the whole reason
    it is a separate pass instead of another branch inside ``parse_band``:
    quantity words participate in ``parse_band``'s price and name
    selection, and widening the shapes it recognizes there would silently
    re-decode names and prices across the corpus.

    Three sources, all gated on the same arithmetic (see
    ``accept_quantity_pair`` -- quantity x unit_price must reproduce the
    item's own printed price to the cent):

    1. An item that already carries both is left alone.
    2. An item that carries a quantity but no unit price (every
       leading-quantity row: "2 BURRITO ... 9.98", "2X ...") gets the unit
       price its own price implies, when the division is cent-exact. This
       is the LEAD_QTY path finishing its arithmetic rather than a second
       mechanism.
    3. An item that carries neither is offered candidate word pairs from
       its own band and from ``donors_for`` -- the member and unclaimed
       neighbour bands around it. The first pair that multiplies out wins.
       Trader Joe's "6 @ $0.49" reaching OCR as "6" / "8" / "S0.49" is the
       motivating case: no clean glyph survives, but 6 x 0.49 == 2.94 is
       unambiguous, and the receipt's own "Items in Transaction: 10"
       corroborates it (4 single items + 6 lemons).

    ``donors_for`` maps item index -> candidate donor bands (each a list
    of word dicts). Omitted, only sources 1-3-own-band apply.
    """
    from receipt_upload.line_items.geometry import (
        accept_quantity_pair,
        implied_unit_price,
        quantity_candidates,
    )

    for idx, it in enumerate(items):
        price = it.get("price")
        if it.get("quantity") is not None and it.get("unit_price") is not None:
            continue
        if it.get("quantity") is not None:
            unit = implied_unit_price(it["quantity"], price)
            if unit is not None:
                it["unit_price"] = unit
            continue
        bands = [it.get("band") or []]
        bands.extend((donors_for or {}).get(idx) or [])
        for donor in bands:
            hit = next(
                (
                    c
                    for c in quantity_candidates(list(donor))
                    if accept_quantity_pair(
                        c["quantity"], c["unit_price"], price
                    )
                ),
                None,
            )
            if hit is None:
                continue
            it["quantity"] = hit["quantity"]
            it["unit_price"] = hit["unit_price"]
            # Provenance follows the arithmetic: point the quantity span
            # at the two words that proved it, so word-level QUANTITY /
            # UNIT_PRICE derivation names the right words even when the
            # pair came from a neighbouring band.
            it["qty_word_ids"] = list(hit["qty_word_ids"])
            break
    return items


def decode_band_blocks(
    ocr_receipt: dict, priors: dict, summary: dict | None = None
) -> list[dict]:
    """Block decode over deskewed visual bands (the corrected unit).

    ``summary`` (optional {subtotal, tax, grand_total}) enables the
    non-product band filter: printed summary figures leaking into the
    ITEMS zone are dropped via filter_summary_figure_items. Callers
    without a summary (golden gate, ingest paths before the summary
    exists) pass None and get the unfiltered decode.
    """
    from receipt_upload.line_items.geometry import (
        NON_PRODUCT_NOTE_RE,
        SALE_PRICE_RE,
        WAS_PRICE_RE,
        is_multi_buy_promo_annotation,
        is_settlement_row,
        is_unit_rate_row,
        parse_band,
    )

    bands = _zone_bands(ocr_receipt)
    if not bands:
        return []
    for b in bands:
        # Settlement (BALANCE DUE / CREDIT / CHANGE / Balance to pay) and
        # price-comparison ("WAS: $3.59 each") bands are never items, even
        # when a broken ITEMS section includes them and regardless of any
        # template prior. Strip amounts before the settlement test so
        # "CHANGE 0.00" reduces to its vocabulary.
        #
        # is_unit_rate_row is applied HERE and not in geometry's
        # _is_non_product_row, which shares the other four guards. That
        # function answers "where does the ITEMS zone end?" for boundary
        # extension, and a weight annotation sits BETWEEN two products --
        # treating it as a terminator would stop a scan mid-zone. This
        # guard answers a different question: is this band's amount a
        # price? Same row, different verdicts, deliberately.
        #
        # is_multi_buy_promo_annotation lives here for the same reason: a
        # "2.99 EACH 2 OR MORE @ 2.50 .49 -" note sits under the product
        # it describes, mid-zone, and none of its amounts is a price.
        bare = re.sub(r"\$?\d[\d.,]*", " ", b["text"]).strip()
        if (
            is_settlement_row(bare)
            or WAS_PRICE_RE.search(b["text"])
            or SALE_PRICE_RE.search(b["text"])
            or NON_PRODUCT_NOTE_RE.search(b["text"])
            or is_unit_rate_row(b["text"], len(b["amounts"]))
            or is_multi_buy_promo_annotation(b["text"])
        ):
            b["role"] = "OUTSIDE"
            continue
        prior = priors.get(b["template"])
        if prior and prior["purity"] >= 0.75 and prior["support"] >= 2:
            b["role"] = prior["role"]
        elif b["amounts"]:
            b["role"] = "PRICE"
        elif re.search(r"[A-Za-z]{3,}", b["text"]):
            b["role"] = "MEMBER"
        else:
            b["role"] = "OUTSIDE"

    price_idx = [i for i, b in enumerate(bands) if b["role"] == "PRICE"]

    # META absorption, ported from extract_items -- the corpus sweep vetoed
    # the decoder without it (match 415->389, +70 items): qty bands
    # ("2 @ 8.99") and price echoes emitted as their own items on formats
    # outside the golden set. A PRICE band with no real name is absorbed by
    # an ADJACENT price band when its qty*unit explains that neighbor's
    # price, or when it merely echoes the neighbor's price with SKU/qty
    # signature. Absorbed bands transplant quantity and stop being items.
    from receipt_upload.line_items.geometry import (
        SKU_LIKE_RE,
        _name_is_real,
        is_for_deal_annotation,
    )

    # zone price column (same convention as decode_blocks: right-most
    # amount-word x; "in column" = within 0.15)
    _zone_amt_x = [
        w["x"] for b in bands for w in b["words"] if _line_amounts([w])
    ]
    zone_col_x = max(_zone_amt_x) if _zone_amt_x else None

    parsed_cache: dict[int, dict | None] = {
        p: parse_band(list(bands[p]["words"])) for p in price_idx
    }
    absorbed: set[int] = set()
    absorbed_into: dict[int, list[int]] = {}
    for pos, p in enumerate(price_idx):
        mp = parsed_cache[p]
        if mp is None:
            continue
        for_deal = is_for_deal_annotation(
            mp.get("raw_text") or bands[p]["text"]
        )
        # FOR-deal annotations ("2.00 FOR 3 @ 3") carry letters, so
        # _name_is_real is true and the unnamed-echo path never runs.
        # A named SKU that is not a FOR-deal still skips absorption
        # (Wild Fork two items at 8.98).
        if _name_is_real(mp.get("name") or "") and not for_deal:
            continue
        qty, unit = mp.get("quantity"), mp.get("unit_price")
        for npos in (pos - 1, pos + 1):
            if not 0 <= npos < len(price_idx):
                continue
            q = price_idx[npos]
            if q in absorbed:
                continue
            nb = parsed_cache[q]
            if nb is None or nb.get("price") is None:
                continue
            if (
                qty is not None
                and unit is not None
                and abs(qty * unit - nb["price"]) <= 0.02
            ):
                if nb.get("quantity") is None:
                    nb["quantity"], nb["unit_price"] = qty, unit
                    nb["qty_word_ids"] = list(mp.get("qty_word_ids") or [])
                absorbed.add(p)
                absorbed_into.setdefault(q, []).append(p)
                break
            # Echo absorption ONLY into a real-named neighbor -- the same
            # constraint extract_items enforces via kind==ITEM. Without it,
            # Wild Fork's genuinely distinct same-priced SKU rows (two
            # items at 8.98) absorb each other: measured recall 100->45%.
            if (
                mp.get("price") is not None
                and _name_is_real(nb.get("name") or "")
                and abs(mp["price"]) == abs(nb["price"])
                and (
                    SKU_LIKE_RE.search(mp.get("raw_text") or "")
                    or qty is not None
                    or for_deal
                )
            ):
                if qty is not None and nb.get("quantity") is None:
                    nb["quantity"], nb["unit_price"] = qty, unit
                    nb["qty_word_ids"] = list(mp.get("qty_word_ids") or [])
                absorbed.add(p)
                absorbed_into.setdefault(q, []).append(p)
                break
            # Unit-price echo with the qty prefix lost to OCR ("2 @ 3.49"
            # reads as bare "3.49" under a 6.98 item): a bare-amount band
            # (no name, no qty, no SKU) whose amount divides a real-named
            # neighbor's price by an integer 2..12 is that neighbor's
            # unit price. The multiple recovers the quantity.
            #
            # Column gate: only LEFT-column amounts are echoes. A bare
            # amount sitting IN the price column is a real (unnamed) item
            # -- the corpus vetoed the arithmetic test alone: $7.00 next
            # to a $14.00 pizza and $11.99 popcorn next to 3x$11.99
            # tickets are coincidental multiples, both price-column.
            in_price_col = zone_col_x is not None and any(
                abs(w["x"] - zone_col_x) < 0.15
                for w in bands[p]["words"]
                if _line_amounts([w])
            )
            if (
                mp.get("price") is not None
                and qty is None
                and not in_price_col
                and not (mp.get("name") or "").strip()
                and not SKU_LIKE_RE.search(mp.get("raw_text") or "")
                and _name_is_real(nb.get("name") or "")
                and mp["price"] > 0
                and nb["price"] > 0
            ):
                ratio = nb["price"] / mp["price"]
                k = round(ratio)
                if 2 <= k <= 12 and abs(nb["price"] - k * mp["price"]) <= 0.02:
                    if nb.get("quantity") is None:
                        nb["quantity"] = float(k)
                        nb["unit_price"] = mp["price"]
                    absorbed.add(p)
                    absorbed_into.setdefault(q, []).append(p)
                    break
    price_idx = [p for p in price_idx if p not in absorbed]
    blocks: dict[int, list[int]] = {p: [] for p in price_idx}
    for i, b in enumerate(bands):
        if b["role"] != "MEMBER":
            continue
        prev_p = max((p for p in price_idx if p < i), default=None)
        next_p = min((p for p in price_idx if p > i), default=None)
        if prev_p is None and next_p is None:
            continue
        if prev_p is None:
            blocks[next_p].append(i)
        elif next_p is None:
            blocks[prev_p].append(i)
        else:
            blocks[prev_p if (i - prev_p) <= (next_p - i) else next_p].append(
                i
            )

    def _sku_dominated(name: str) -> bool:
        # Numeric SKU + model codes with internal digit/letter transitions
        # can look descriptive to the alpha-run counter (e.g. AB-C2DE34).
        # Require every trailing token to have that shape; sizes/brands
        # such as "WD-40 12OZ" must not lose their printed product name.
        tokens = (name or "").split()
        if (
            len(tokens) >= 2
            and re.fullmatch(r"\d{4,}", tokens[0])
            and all(
                re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", token)
                and re.search(r"\d[A-Za-z]", token)
                for token in tokens[1:]
            )
        ):
            return True
        stripped = re.sub(r"\d{4,}", " ", name or "")
        return len(re.findall(r"[A-Za-z]{2,}", stripped)) < 2

    # Bands no item speaks for: not a price band, not a member of any
    # block. Trader Joe's quantity line reaches OCR as "6 8 S0.49", which
    # carries no parseable amount and no three-letter word, so it lands in
    # OUTSIDE and every existing quantity path skips it. Kept per band
    # index so the quantity pass can offer an item only its own immediate
    # neighbours.
    claimed = set(price_idx) | {i for p in price_idx for i in blocks[p]}
    unclaimed = [i for i in range(len(bands)) if i not in claimed]

    items = []
    donors_for: dict[int, list[list[dict]]] = {}
    # Emission order matches the banded implementation (ascending y --
    # bottom of the receipt first): item order is a pinned guarantee.
    for p in reversed(price_idx):
        parsed = parsed_cache.get(p) or parse_band(list(bands[p]["words"]))
        if parsed is None or parsed.get("price") is None:
            continue
        donors_for[len(items)] = [
            bands[i]["words"]
            for i in sorted(
                set(blocks[p]) | {u for u in unclaimed if abs(u - p) == 1}
            )
        ]
        if parsed.get("quantity") is None:
            # OUTSIDE unit-rate neighbours (`0.21 lb @ 3.99`) are not
            # MEMBER bands, so they never land in `blocks[p]`. They still
            # carry the printed qty that multiplies out to this item.
            donor_idxs = list(blocks[p]) + [
                u for u in unclaimed if abs(u - p) == 1
            ]
            qty_donor_i = None
            for i in donor_idxs:
                mp = parse_band(list(bands[i]["words"]))
                if (
                    mp
                    and mp.get("quantity") is not None
                    and mp.get("unit_price") is not None
                    and abs(
                        mp["quantity"] * mp["unit_price"] - parsed["price"]
                    )
                    <= 0.02
                ):
                    parsed["quantity"] = mp["quantity"]
                    parsed["unit_price"] = mp["unit_price"]
                    parsed["qty_word_ids"] = list(mp.get("qty_word_ids") or [])
                    qty_donor_i = i
                    break
        else:
            qty_donor_i = None
        if _sku_dominated(parsed.get("name") or ""):
            # Donor criterion is _name_is_real (>=3 alpha chars), NOT the
            # two-token SKU test: single-word product names ("BREAD",
            # "YOGURT") are real names, and requiring two tokens silently
            # discarded them -- the boundary-steal guarantee failure the
            # first integration attempt was reverted on.
            cands = [
                (len(bands[i]["text"]), bands[i]["text"], i)
                for i in blocks[p]
                if _name_is_real(bands[i]["text"])
            ]
            if cands:
                donor = max(cands)
                parsed["name"] = donor[1].strip()
                parsed["stacked"] = True
                # The name now comes from the donor band, so its word
                # provenance must follow it. Left pointing at the price
                # band, name_word_ids would name the SKU words instead of
                # the product words for every stacked layout.
                parsed["name_word_ids"] = [
                    {"line_id": w["line_id"], "word_id": w["word_id"]}
                    for w in bands[donor[2]]["words"]
                ]
        if not _name_is_real(parsed.get("name") or ""):
            # No name anywhere: keep the price, flag the quality --
            # identical semantics to the banded path.
            parsed["name_quality"] = "low"
        lids = set(bands[p]["line_ids"])
        if blocks[p]:
            lids.update(*(bands[i]["line_ids"] for i in blocks[p]))
        if qty_donor_i is not None:
            lids.update(bands[qty_donor_i]["line_ids"])
        for i in absorbed_into.get(p, []):
            lids.update(bands[i]["line_ids"])
        parsed["line_ids"] = sorted(lids)
        items.append(parsed)
    # Quantity attachment runs before the summary-figure filter purely so
    # donor indices line up with `items`; the filter reads only price,
    # name and is_discount, so which items it drops cannot depend on it.
    attach_printed_quantities(items, donors_for)
    return filter_summary_figure_items(items, summary)


def load_default_priors() -> dict:
    """The committed template->role prior asset (v2, self-labeled)."""
    import json
    from pathlib import Path

    # v2: 928 templates self-labeled from 401 corpus receipts whose decoded
    # items reconcile to their own printed subtotal (DeepCPCFG-style labels
    # from records). Harvested from NON-golden receipts only, so the CI
    # floor gate scores golden receipts with priors that never saw them --
    # the train-on-test caveat recorded at integration is resolved.
    # Limitation, measured: self-labeling reinforces the decoder's own
    # systematic beliefs (the WFM tare-weight item survives it); hand
    # labels in the golden set remain the corrective signal.
    path = Path(__file__).parent / "assets" / "block_role_priors_v2.json"
    return json.load(open(path))["templates"]
