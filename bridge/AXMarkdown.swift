import AppKit
import ApplicationServices

// Gemini exposes the formatted answer on its wrapper, and individual runs on
// child text areas. Never use an activity drawer or a different message row.
enum AXMarkdown {
    static func matched(_ description: String, plain: String, hasCode: Bool) -> String? {
        let md = MarkdownReply.cleanAX(description).trimmingCharacters(in: .whitespacesAndNewlines)
        guard !md.isEmpty, md != plain else { return nil }
        let visible = MarkdownReply.cleanAX(plain).trimmingCharacters(in: .whitespacesAndNewlines)
        let parts = md.components(separatedBy: "```")
        if visible.isEmpty {
            return hasCode && parts.count >= 3 && parts.count % 2 == 1 &&
                md.hasPrefix("```") && md.hasSuffix("```") ? md : nil
        }
        guard MarkdownReply.preferCompleteMarkdown(md, plain: visible) != nil else { return nil }
        // Code widgets are siblings of AXTextArea and have no text in AXValue.
        // Compare the remaining text in order, including short replies and tails.
        let body = hasCode && parts.count % 2 == 1 ? parts.indices.filter { $0 % 2 == 0 }.map { parts[$0] }.joined() : md
        let expected = MarkdownReply.alnumScalars(visible)
        guard !expected.isEmpty else { return nil }
        let actual = MarkdownReply.alnumScalars(body)
        if actual == expected { return md }
        let trimmed = body.replacingOccurrences(of: #"\]\(<?https?://[^\s)]+>?\)"#, with: "]", options: .regularExpression)
            .replacingOccurrences(of: #"(?m)^\s*[0-9]+[.)]\s+"#, with: "", options: .regularExpression)
        return MarkdownReply.alnumScalars(trimmed) == expected ? md : nil
    }

    // RTF retains link destinations and monospaced spans that the wrapper may
    // omit. A label must be unique and outside fences and existing markup.
    static func enrich(_ markdown: String, attributed: NSAttributedString) -> String {
        guard attributed.length > 0, attributed.length <= 64000 else { return markdown }
        var result = markdown
        var budget = 128
        attributed.enumerateAttributes(in: NSRange(location: 0, length: attributed.length)) { attributes, range, stop in
            guard budget > 0 else { stop.pointee = true; return }
            let label = (attributed.string as NSString).substring(with: range)
            guard !label.isEmpty, !label.contains("\n"), label == label.trimmingCharacters(in: .whitespaces) else { return }
            let replacement: String
            if let link = attributes[.link] {
                let url = (link as? URL) ?? (link as? String).flatMap(URL.init(string:))
                guard let url, ["http", "https"].contains(url.scheme?.lowercased() ?? ""), url.host != nil,
                      !label.contains("["), !label.contains("]") else { return }
                replacement = "[\(label)](<\(url.absoluteString)>)"
            } else if let font = attributes[.font] as? NSFont,
                      font.isFixedPitch || font.fontName.lowercased().contains("mono"), !label.contains("`") {
                replacement = "`\(label)`"
            } else { return }
            budget -= 1
            guard let match = result.range(of: label, options: .literal),
                  result[match.upperBound...].range(of: label, options: .literal) == nil else { return }
            let before = result[..<match.lowerBound]
            let after = result[match.upperBound...]
            guard !before.hasSuffix("["), !after.hasPrefix("]"), !before.hasSuffix("`"), !after.hasPrefix("`"),
                  before.filter({ $0 == "`" }).count % 2 == 0 else { return }
            result.replaceSubrange(match, with: replacement)
        }
        return result
    }

    static func richText(_ element: AXUIElement, matching text: String) -> NSAttributedString? {
        let length = text.utf16.count
        guard length > 0, length <= 64000 else { return nil }
        var range = CFRange(location: 0, length: length)
        var raw: CFTypeRef?
        guard let arg = AXValueCreate(.cfRange, &range),
              AXUIElementCopyParameterizedAttributeValue(element, "AXRTFForRange" as CFString, arg, &raw) == .success,
              let data = raw as? Data, data.count <= 2_000_000,
              let rich = NSAttributedString(rtf: data, documentAttributes: nil),
              MarkdownReply.cleanAX(rich.string) == MarkdownReply.cleanAX(text) else { return nil }
        return rich
    }
}
