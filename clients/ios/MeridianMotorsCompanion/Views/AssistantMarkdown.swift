//
//  AssistantMarkdown.swift
//  MeridianMotorsCompanion
//
//  The assistant's answers can arrive as markdown: the text runtime's photo answers use
//  "**Your box:**" and "- " lists (video o3's P9 take, 2026-11-11). The Assistant tab's
//  bubble showed the markers as text. This renders the basic set the same way for owners
//  and fleet users: bold and italics as styled text, list items as "•" lines, headings
//  as bold lines, tables flattened, rules and quote markers dropped. Prompt 430;
//  issue issues/2026-11-11-ios-owner-handoff-fleet-wording/.
//
//  Pure, so every rule has a unit test (`AssistantMarkdownTests`). Only assistant
//  bubbles go through it; the user's own words are shown as typed or heard.
//

import Foundation

enum AssistantMarkdown {

    /// The bubble's text.
    ///
    /// Block markers are rewritten first (`prepareBlocks`), because the inline parser
    /// leaves them as text; then inline markdown is parsed with
    /// `.inlineOnlyPreservingWhitespace`, which keeps every line break. Links keep their
    /// words but lose the link attribute, so an answer never carries a tappable URL
    /// (same rule as `AVXFindingCard.linkSafeAttributedDetail`). Text with no markdown
    /// comes out character for character, so spoken safety directives are unchanged.
    static func attributed(_ text: String) -> AttributedString {
        let prepared = escapeLiteralMarks(prepareBlocks(text))
        var out: AttributedString
        if let parsed = try? AttributedString(
            markdown: prepared,
            options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)) {
            out = parsed
        } else {
            out = AttributedString(stripInlineMarkers(prepared))
        }
        for run in out.runs where run.link != nil {
            out[run.range].link = nil
        }
        return out
    }

    /// Marks a sentence uses literally, escaped so the parser leaves them as typed
    /// (review cycles 2 and 3; probed against Foundation's parser):
    /// - `*` between two letters or digits ("30*20*16 in" otherwise renders "302016 in",
    ///   "20" in italics: CommonMark lets `*` emphasise inside a word; "30cm*20cm" too).
    ///   Intended emphasis has a space or punctuation outside it, and the inner stars of
    ///   `**` touch another `*`, so neither is affected;
    /// - a single `~` not already escaped ("30~40 psi or 50~60 psi" otherwise renders
    ///   "3040 psi or 5060 psi", struck through). A double `~~` is still strikethrough.
    /// Code spans are left alone: the parser doesn't process escapes inside backticks, so
    /// an escape there would show.
    static func escapeLiteralMarks(_ text: String) -> String {
        let patterns = [#"(?<=[\p{L}\p{N}])\*(?=[\p{L}\p{N}])"#, #"(?<![~\\])~(?!~)"#]
        var segments = text.components(separatedBy: "`")
        for i in stride(from: 0, to: segments.count, by: 2) {
            for pattern in patterns {
                segments[i] = segments[i].replacingOccurrences(
                    of: pattern, with: #"\\$0"#, options: .regularExpression)
            }
        }
        return segments.joined(separator: "`")
    }

    /// Line by line, keeping each line's indent:
    /// - "- ", "* " and "+ " list items become "• ";
    /// - "#" to "######" headings become a bold line;
    /// - "> " quote markers are dropped;
    /// - rules ("---", "***", "___", "- - -") are dropped;
    /// - tables are flattened first (`flattenMarkdownTables`, shared with Discover).
    /// Numbered items ("1. Measure") are left as typed: they already read as a list.
    static func prepareBlocks(_ text: String) -> String {
        var lines: [String] = []
        for line in flattenMarkdownTables(text).components(separatedBy: "\n") {
            let indent = String(line.prefix(while: { $0 == " " || $0 == "\t" }))
            let body = String(line.dropFirst(indent.count))
            if isRule(body) { continue }
            if let item = listItem(body) {
                lines.append(indent + "• " + item)
            } else if let title = heading(body) {
                lines.append(title.isEmpty ? indent : indent + "**" + title + "**")
            } else if let quoted = quoteBody(body) {
                lines.append(indent + quoted)
            } else {
                lines.append(line)
            }
        }
        return lines.joined(separator: "\n")
    }

    /// "- x", "* x", "+ x" → "x"; nil for anything else ("-5 °C", "**bold**").
    private static func listItem(_ body: String) -> String? {
        for marker in ["- ", "* ", "+ "] where body.hasPrefix(marker) {
            return String(body.dropFirst(marker.count).drop(while: { $0 == " " }))
        }
        return nil
    }

    /// "## Fit check ##" → "Fit check"; nil when the line isn't a heading ("#1 pick").
    /// Only a closing run of "#" after a space is dropped, so "## #1 pick" keeps "#1".
    private static func heading(_ body: String) -> String? {
        let hashes = body.prefix(while: { $0 == "#" }).count
        guard (1...6).contains(hashes) else { return nil }
        let rest = body.dropFirst(hashes)
        guard rest.isEmpty || rest.first == " " else { return nil }
        var title = rest.trimmingCharacters(in: .whitespaces)
        let closing = title.reversed().prefix(while: { $0 == "#" }).count
        if closing == title.count {
            title = ""
        } else if closing > 0, title.dropLast(closing).last == " " {
            title = String(title.dropLast(closing)).trimmingCharacters(in: .whitespaces)
        }
        return title.replacingOccurrences(of: "**", with: "")
    }

    /// "> text" → "text"; nil for anything else. ">40 psi", "> 40 psi", "> -5 °C" and
    /// "> $40" are left as typed: a ">" before a number is a threshold, not a quote.
    private static func quoteBody(_ body: String) -> String? {
        guard body.hasPrefix("> ") else { return nil }
        let text = String(body.dropFirst(2).drop(while: { $0 == " " }))
        let lead = text.drop(while: { "-+$€£.".contains($0) })
        if let first = lead.first, first.isNumber { return nil }
        return text
    }

    /// Three or more of the same "-", "*" or "_", spaces allowed between them.
    private static func isRule(_ body: String) -> Bool {
        let marks = body.filter { $0 != " " }
        guard marks.count >= 3, let first = marks.first, "-*_".contains(first) else { return false }
        return marks.allSatisfy { $0 == first }
    }

    /// Fallback if the parser ever refuses the text: drop the markers rather than show them.
    private static func stripInlineMarkers(_ text: String) -> String {
        text.replacingOccurrences(of: "**", with: "")
            .replacingOccurrences(of: "__", with: "")
            .replacingOccurrences(of: "`", with: "")
    }
}
