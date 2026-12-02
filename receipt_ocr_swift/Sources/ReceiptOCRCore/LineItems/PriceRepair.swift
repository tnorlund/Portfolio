import Foundation

/// Swift port of the printed-total constraint and the gated price repair
/// from `receipt_upload/receipt_upload/line_items/`:
/// `geometry.reconcile_extracted_items`, `geometry.constrain_items_to_baseline`,
/// `blocks.repair_priceless_band` and the trial ladder in
/// `geometry.extract_items`.
///
/// Everything here rewrites OCR text into a price, which is a guess, so
/// none of it runs in `zoneBands`. `extractParsedItems` trials it tier by
/// tier and keeps a tier only when the decode then equals the printed
/// total to the cent AND every repaired word is the price of a counted
/// item:
///
///   tier 0  the original pure join ("5." + "79", "5" + ".99")
///   tier 1  + a price printed with no leading zero: ".88T" -> "0.88T"
///   tier 2  + shattered flagged prices: "2." + "50F", "." + "88T"
///   tier 3  + the O->0 / Z->2 glyph repair: "Z." + "50F"
///
/// CVS image 896da801 is the motivating receipt for tiers 1-3. Every
/// character class is explicit ASCII (or an explicit code-point range) so
/// this and Python cannot disagree on Unicode by construction.

/// PRICE_FRAGMENT_MAX_LEVEL
let priceFragmentMaxLevel = 3
/// PRICE_FRAGMENT_X_GAP
let priceFragmentXGap = 0.08
/// _MAX_CONSTRAINT_DROPS / _MAX_CONSTRAINT_CANDIDATES
private let maxConstraintDrops = 3
private let maxConstraintCandidates = 8

// MARK: - Fragment shapes

/// Port of `blocks._join_price_fragment_pair` (tier 0).
func joinPriceFragmentPair(_ left: String, _ right: String) -> String? {
    if LineItemRegex.fragmentLeft.fullMatch(left) != nil,
        LineItemRegex.fragmentRight.fullMatch(right) != nil
    {
        return left.replacingOccurrences(of: ",", with: ".") + right
    }
    if LineItemRegex.fragmentBareLeft.fullMatch(left) != nil,
        LineItemRegex.fragmentDotCents.fullMatch(right) != nil
    {
        return left + right
    }
    return nil
}

/// _GLYPH_DIGITS
private func glyphDigits(_ s: String) -> String {
    var out = String.UnicodeScalarView()
    for u in s.unicodeScalars {
        switch u.value {
        case 79, 111: out.append("0")
        case 90, 122: out.append("2")
        default: out.append(u)
        }
    }
    return String(out)
}

/// Port of `blocks._join_new_shape`: tier 2 / tier 3 joins, band end only.
func joinNewShape(
    _ left: String, _ right: String, level: Int, atBandEnd: Bool
) -> String? {
    if level < 2 || !atBandEnd { return nil }
    let flaggedCents =
        LineItemRegex.repairFlaggedCents.fullMatch(right) != nil
    if LineItemRegex.fragmentLeft.fullMatch(left) != nil, flaggedCents {
        return left.replacingOccurrences(of: ",", with: ".") + right
    }
    if let lone = LineItemRegex.repairLoneSep.fullMatch(left), flaggedCents {
        return (lone.group(1) ?? "") + "0." + right
    }
    if level < 3 { return nil }
    guard let lm = LineItemRegex.repairGlyphLeft.fullMatch(left),
        let rm = LineItemRegex.repairGlyphRight.fullMatch(right)
    else { return nil }
    let dollars = lm.group(2) ?? ""
    let cents = rm.group(1) ?? ""
    // "OZ" / "oz" in any case: a unit, not digits.
    func isOZ(_ s: String) -> Bool {
        let v = s.unicodeScalars.map(\.value)
        return v.count == 2 && (v[0] == 79 || v[0] == 111)
            && (v[1] == 90 || v[1] == 122)
    }
    if isOZ(dollars) || isOZ(cents) { return nil }
    let fixed = glyphDigits(dollars)
    return (lm.group(1) ?? "") + (fixed.isEmpty ? "0" : fixed) + "."
        + glyphDigits(cents) + (rm.group(2) ?? "")
}

/// Port of `blocks._row_context_allows_price`. `row` is the band
/// x-sorted, `start` the index of the first price token, `ownDollars`
/// whether the repair is a join whose left fragment already carries the
/// dollars. An allow-list over `repairTokenClass`:
///
/// * no token left of the price may be `foreign`, wherever it stands;
/// * walking left from the price, every token must be `noise` or `cents`
///   until a `name` token is reached -- a bare integer, a sign alone or
///   attached, a currency-wrapped figure, a glyph-confused number or
///   stray punctuation in that stretch refuses;
/// * one exception, for a join with its own dollars only: the token
///   directly before it may be an ASCII-alphanumeric size ("1ZZ 2. 50F");
/// * a `name` token must be found;
/// * the price must sit in the zone's price column when there is one.
func rowContextAllowsPrice(
    row: [ZoneWord], start: Int, colX: Double?, ownDollars: Bool
) -> Bool {
    if let colX, abs(row[start].x - colX) >= priceColumnXTol { return false }
    let classes = row[..<start].map { repairTokenClass($0.text) }
    if classes.contains(.foreign) { return false }
    var i = start - 1
    while i >= 0 {
        switch classes[i] {
        case .name:
            return true
        case .noise, .cents:
            break
        case .glyph
        where ownDollars && i == start - 1
            && row[i].text.unicodeScalars.allSatisfy({
                let v = $0.value
                return (v >= 48 && v <= 57) || (v >= 65 && v <= 90)
                    || (v >= 97 && v <= 122)
            }):
            break
        default:
            return false
        }
        i -= 1
    }
    return false
}

/// Port of `blocks.repair_priceless_band`: trial-repair one band that has
/// no line price. Returns the band's words (x-sorted, repaired words with
/// new text) and the keys of the repaired words.
///
/// Applied to every tier, original join included: a discount row is never
/// repaired, `rowContextAllowsPrice` must accept the tokens left of the
/// price, and a repair worth 0.00 is not made (`zeroOnly` handles free
/// rows separately, on independent evidence: a taxability flag as well as
/// the name and the price column).
func repairPricelessBand(
    _ band: [ZoneWord], level: Int, colX: Double? = nil,
    zeroOnly: Bool = false
) -> (words: [ZoneWord], repaired: Set<WordKey>) {
    let row = band.stableSorted { $0.x < $1.x }
    let joinedText = row.map(\.text).joined(separator: " ").uppercased()
    if discountWordRegex.hasMatch(joinedText) { return (row, []) }
    var end = row.count
    while end > 0,
        LineItemRegex.taxFlagWord.fullMatch(row[end - 1].text) != nil
    {
        end -= 1
    }

    func accept(
        _ text: String, start: Int, last: Int, supplies: Bool
    ) -> Bool {
        // Every repaired text is "$?D*.DD" plus an optional flag, so the
        // ASCII digits and the dot are the whole value.
        var digits = String.UnicodeScalarView()
        for u in text.unicodeScalars
        where (u.value >= 48 && u.value <= 57) || u.value == 46 {
            digits.append(u)
        }
        guard let value = Double(String(digits)) else { return false }
        let isZero = value < 0.005
        if isZero != zeroOnly { return false }
        if isZero {
            let lastScalar = text.unicodeScalars.last?.value ?? 0
            // T F N O A B X
            let fused = [84, 70, 78, 79, 65, 66, 88].contains(lastScalar)
            let split =
                last + 1 < row.count
                && LineItemRegex.taxFlagWord.fullMatch(row[last + 1].text)
                    != nil
            if !(fused || split) { return false }
        }
        return rowContextAllowsPrice(
            row: row, start: start, colX: colX,
            ownDollars: !(supplies || isZero)
        )
    }

    var out: [ZoneWord] = []
    var repaired: Set<WordKey> = []
    var i = 0
    while i < row.count {
        let w = row[i]
        var text: String?
        var span = 1
        if i + 1 < row.count {
            let gap = row[i + 1].x - w.x
            if gap >= 0, gap < priceFragmentXGap {
                let nxt = row[i + 1].text
                let legacy = joinPriceFragmentPair(w.text, nxt)
                let joined =
                    legacy
                    ?? joinNewShape(
                        w.text, nxt, level: level, atBandEnd: i + 2 == end
                    )
                if let joined,
                    accept(
                        joined, start: i, last: i + 1,
                        supplies: LineItemRegex.repairLoneSep.fullMatch(w.text)
                            != nil
                    )
                {
                    text = joined
                    span = 2
                }
            }
        }
        if text == nil, level >= 1, i == end - 1,
            let m = LineItemRegex.repairLeadingDot.fullMatch(w.text)
        {
            let restored =
                (m.group(1) ?? "") + "0." + (m.group(2) ?? "")
                + (m.group(3) ?? "")
            if accept(restored, start: i, last: i, supplies: true) {
                text = restored
            }
        }
        guard let text else {
            out.append(w)
            i += 1
            continue
        }
        out.append(
            ZoneWord(
                lineId: w.lineId, wordId: w.wordId, text: text,
                x: w.x, yMid: w.yMid, h: w.h
            )
        )
        repaired.insert(WordKey(lineId: w.lineId, wordId: w.wordId))
        i += span
    }
    return (out, repaired)
}

/// Port of `geometry._words_with_repaired_bands`: trial-repair every band
/// that has no two-decimal amount. nil when no band changed.
func wordsWithRepairedBands(
    words: [ZoneWord], zoneLineIds: Set<Int>, level: Int,
    zeroOnly: Bool = false
) -> (words: [ZoneWord], repaired: Set<WordKey>)? {
    let section = words.filter { zoneLineIds.contains($0.lineId) }
    if section.isEmpty { return nil }
    // Right-most line-price x is the price column; nil when the zone has
    // no price at all.
    let colX = section.filter(isLinePriceWord).map(\.x).max()
    var rebuilt: [ZoneWord] = []
    var repaired: Set<WordKey> = []
    for band in bandWords(section) {
        if band.contains(where: isLinePriceWord) {
            rebuilt.append(contentsOf: band)
            continue
        }
        let fixed = repairPricelessBand(
            band, level: level, colX: colX, zeroOnly: zeroOnly
        )
        repaired.formUnion(fixed.repaired)
        rebuilt.append(contentsOf: fixed.repaired.isEmpty ? band : fixed.words)
    }
    if repaired.isEmpty { return nil }
    let outside = words.filter { !zoneLineIds.contains($0.lineId) }
    return (outside + rebuilt, repaired)
}

// MARK: - Printed-total constraint

private func asDecoded(_ p: ParsedBand) -> DecodedLineItem {
    DecodedLineItem(
        name: p.name, price: p.price, quantity: p.quantity,
        unitPrice: p.unitPrice, isDiscount: p.isDiscount,
        nameQuality: p.nameQuality, lineIds: p.lineIds, rawText: p.rawText
    )
}

/// Python `_recon_eval`: the shape `itemsBoundaryExtensionGuard` consumes.
private func reconEval(_ r: ReconcileResult) -> ItemsZoneEvaluation {
    var delta: Double?
    if let sum = r.itemSum, let base = r.baseline {
        delta = pythonRound2(sum - base)
    }
    return ItemsZoneEvaluation(
        status: r.status, itemsSum: r.itemSum, baseline: r.baseline,
        delta: delta, nItems: 0, collapsedBanding: false
    )
}

/// Port of `geometry._constraint_guard`.
private func constraintGuard(
    before: ItemsZoneEvaluation, after: ItemsZoneEvaluation
) -> Bool {
    if before.status == "no-baseline" {
        return after.status == "match" && after.delta != nil
    }
    return itemsBoundaryExtensionGuard(before: before, after: after).verified
}

/// Python `_recon_sort_key` without the extras: (status rank, |delta|).
private func reconSortKey(_ r: ReconcileResult) -> (Int, Double) {
    var diff = 99.0
    if let sum = r.itemSum, let base = r.baseline { diff = abs(sum - base) }
    return (boundaryReconRank[r.status] ?? 9, diff)
}

/// `itertools.combinations(pool, k)`, in the same lexicographic order.
private func combinations(_ pool: [Int], _ k: Int) -> [[Int]] {
    if k == 0 { return [[]] }
    if pool.count < k { return [] }
    var out: [[Int]] = []
    var idx = Array(0..<k)
    while true {
        out.append(idx.map { pool[$0] })
        var i = k - 1
        while i >= 0, idx[i] == i + pool.count - k { i -= 1 }
        if i < 0 { break }
        idx[i] += 1
        if i + 1 < k {
            for j in (i + 1)..<k { idx[j] = idx[j - 1] + 1 }
        }
    }
    return out
}

/// Lexicographic `<` on Int arrays (Python tuple comparison).
private func lexLess(_ a: [Int], _ b: [Int]) -> Bool {
    for (x, y) in zip(a, b) where x != y { return x < y }
    return a.count < b.count
}

/// Port of `geometry.reconcile_extracted_items`: the PUBLIC reconciliation
/// of a decode. Discounts are excluded from the sum unless counting a
/// subset of them strictly shrinks |delta| and improves the status (BOGO /
/// void / coupon lines that already sit in ITEMS are the arithmetic).
///
/// Every caller that reports a status for decoded items uses this one
/// function -- the printed-total constraint, the gated price repair,
/// `evaluateItemsZone` and the on-device structure pipeline -- because the
/// repair accepts a decode on exactly this sum. A caller that excluded
/// every discount reported 4.01 "near" for a receipt the repair had
/// reconciled at 3.01 (3.00 + a repaired 1.01 - a 1.00 coupon).
public func reconcileExtractedLineItems(
    items: [DecodedLineItem], summary: LineItemSummary?
) -> ReconcileResult {
    let excluded = reconcileLineItemsDetailed(
        items: items.filter { !$0.isDiscount }, summary: summary
    )
    if excluded.status == "match" || summary == nil { return excluded }
    var discountIdx = items.indices.filter { items[$0].isDiscount }
    if discountIdx.isEmpty { return excluded }
    if discountIdx.count > maxConstraintCandidates {
        discountIdx = Array(discountIdx.prefix(maxConstraintCandidates))
    }
    let before = reconEval(excluded)
    var best = excluded
    let baseKey = reconSortKey(excluded)
    var bestKey = (baseKey.0, baseKey.1, 0)
    for k in 1...discountIdx.count {
        for combo in combinations(discountIdx, k) {
            let include = Set(combo)
            let priced = items.indices
                .filter { !items[$0].isDiscount || include.contains($0) }
                .map { items[$0] }
            let candidate = reconcileLineItemsDetailed(
                items: priced, summary: summary
            )
            if !constraintGuard(before: before, after: reconEval(candidate)) {
                continue
            }
            let ck = reconSortKey(candidate)
            let key = (ck.0, ck.1, k)
            if key < bestKey {
                best = candidate
                bestKey = key
            }
        }
    }
    return best
}

/// `reconcileExtractedLineItems` over the decoder's own band objects.
func reconcileExtractedItems(
    _ items: [ParsedBand], summary: LineItemSummary?
) -> ReconcileResult {
    reconcileExtractedLineItems(items: items.map(asDecoded), summary: summary)
}

/// Port of `geometry._is_unnamed_priced_band`.
private func isUnnamedPricedBand(_ item: ParsedBand) -> Bool {
    !item.name.unicodeScalars.contains {
        ($0.value >= 65 && $0.value <= 90) || ($0.value >= 97 && $0.value <= 122)
    }
}

/// Port of `geometry.constrain_items_to_baseline`: drop unnamed priced
/// bands iff the printed total then reconciles better.
func constrainItemsToBaseline(
    _ items: [ParsedBand], summary: LineItemSummary?
) -> [ParsedBand] {
    if items.isEmpty || summary == nil { return items }
    let baseline = reconcileExtractedItems(items, summary: summary)
    if baseline.status == "match" { return items }
    let before = reconEval(baseline)

    struct Winner {
        let rank: Int
        let diff: Double
        let count: Int
        let prefer: [Int]
        let drop: [Int]
    }
    var winners: [Winner] = []
    var droppable = items.indices.filter {
        !items[$0].isDiscount && isUnnamedPricedBand(items[$0])
    }
    if droppable.count > maxConstraintCandidates {
        droppable = Array(droppable.prefix(maxConstraintCandidates))
    }
    let maxK = min(maxConstraintDrops, droppable.count)
    if maxK >= 1 {
        for k in 1...maxK {
            for drop in combinations(droppable, k) {
                let dropSet = Set(drop)
                let remaining = items.indices
                    .filter { !dropSet.contains($0) }.map { items[$0] }
                if remaining.isEmpty { continue }
                let after = reconcileExtractedItems(remaining, summary: summary)
                if !constraintGuard(before: before, after: reconEval(after)) {
                    continue
                }
                let key = reconSortKey(after)
                winners.append(
                    Winner(
                        rank: key.0, diff: key.1, count: drop.count,
                        // Prefer later bands at every position.
                        prefer: drop.sorted(by: >).map { -$0 },
                        drop: drop
                    )
                )
            }
        }
    }
    guard
        let win = winners.min(by: { a, b in
            if a.rank != b.rank { return a.rank < b.rank }
            if a.diff != b.diff { return a.diff < b.diff }
            if a.count != b.count { return a.count < b.count }
            if a.prefer != b.prefer { return lexLess(a.prefer, b.prefer) }
            return lexLess(a.drop, b.drop)
        })
    else { return items }
    let dropSet = Set(win.drop)
    return items.indices.filter { !dropSet.contains($0) }.map { items[$0] }
}

// MARK: - extract_items

/// Port of `geometry.extract_items`: decode, constrain to the printed
/// total, then -- only with a summary and only when the decode is not
/// already cent-exact -- trial the price-repair tiers, narrowest first.
/// A tier ships only on a cent-exact printed-total match in which every
/// repaired word is the price of a returned, positive, non-discount
/// item. Free (0.00) rows are recovered afterwards on independent
/// evidence, whichever route made the receipt exact.
func extractParsedItems(
    words: [ZoneWord], zoneLineIds: Set<Int>, priors: [String: RolePrior],
    summary: LineItemSummary?
) -> [ParsedBand] {
    func decode(_ trialWords: [ZoneWord]) -> ([ParsedBand], Bool) {
        let decoded = constrainItemsToBaseline(
            decodeBandBlocks(
                words: trialWords, zoneLineIds: zoneLineIds, priors: priors,
                summary: summary
            ),
            summary: summary
        )
        let result = reconcileExtractedItems(decoded, summary: summary)
        var exact = false
        if let sum = result.itemSum, let base = result.baseline {
            exact = abs(sum - base) < 0.005
        }
        return (decoded, exact)
    }

    let (constrained, exact) = decode(words)
    if summary == nil { return constrained }

    var chosen: [ParsedBand]? = exact ? constrained : nil
    var chosenWords = words
    if chosen == nil {
        var tried: [[String]] = []
        for level in 0...priceFragmentMaxLevel {
            guard
                let trial = wordsWithRepairedBands(
                    words: words, zoneLineIds: zoneLineIds, level: level
                )
            else { continue }
            let signature = trial.words.map(\.text)
            if tried.contains(signature) { continue }
            tried.append(signature)
            let (items, trialExact) = decode(trial.words)
            if !trialExact { continue }
            var priced: [WordKey: ParsedBand] = [:]
            for item in items {
                if let key = item.priceWordKey { priced[key] = item }
            }
            let counted = trial.repaired.allSatisfy { key in
                guard let item = priced[key] else { return false }
                return !item.isDiscount && item.price > 0.005
            }
            if counted {
                chosen = items
                chosenWords = trial.words
                break
            }
        }
    }
    guard let chosen else { return constrained }

    if let free = wordsWithRepairedBands(
        words: chosenWords, zoneLineIds: zoneLineIds,
        level: priceFragmentMaxLevel, zeroOnly: true
    ) {
        let (withFree, stillExact) = decode(free.words)
        func isFree(_ p: ParsedBand) -> Bool {
            p.priceWordKey.map { free.repaired.contains($0) } ?? false
        }
        let added = withFree.filter(isFree)
        let kept = withFree.filter { !isFree($0) }
        let same =
            kept.count == chosen.count
            && zip(kept, chosen).allSatisfy {
                $0.name == $1.name && $0.price == $1.price
                    && $0.isDiscount == $1.isDiscount
            }
        if stillExact, added.count == free.repaired.count,
            added.allSatisfy({ abs($0.price) < 0.005 && !$0.isDiscount }),
            same
        {
            return withFree
        }
    }
    return chosen
}
