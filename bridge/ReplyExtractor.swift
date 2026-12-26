import AppKit
import Carbon
import ApplicationServices
import CryptoKit

extension Gemini {
    func readableReply(_ content: [AXUIElement], copy: AXUIElement) -> ReadableReply? {
        let rawBody = request.mode == "task"
            ? ReplyBody.taskNodes(content, copy: copy, children: { attr($0, "AXChildren") as? [AXUIElement] ?? [] },
                                  matches: { CFEqual($0, $1) })
            : content
        // Gemini wraps replies containing tables or web-search citations/links in an AXGroup
        // holding one or more AXTextArea nodes. Unwrap those containers while keeping activity
        // drawers (which contain AXStaticText, never AXTextArea) excluded.
        let body: [AXUIElement]
        var hasInlineTableCopy = false
        var wrappers: [(range: Range<Int>, description: String, code: Bool)] = []
        var codeWidgets = 0
        if request.mode == "task" {
            var expanded: [AXUIElement] = []
            func collectWrappedReplyNodes(_ container: AXUIElement, depth: Int, into out: inout [AXUIElement]) {
                guard depth < 8 else { return }
                for child in attr(container, "AXChildren") as? [AXUIElement] ?? [] {
                    if CFEqual(child, copy) { continue }
                    let childRole: String
                    let cid: String
                    if let vals = batchAttrs(child, ["AXRole", "AXIdentifier"]) {
                        childRole = vals[0] as? String ?? ""
                        cid = vals[1] as? String ?? ""
                    } else {
                        childRole = label(child, "AXRole")
                        cid = childRole == "AXButton" ? label(child, "AXIdentifier") : ""
                    }
                    if childRole == "AXTextArea" || childRole == "AXImage" || childRole == "AXTable" || childRole == "AXList" {
                        out.append(child)
                    } else if childRole == "AXButton" {
                        if cid == "code-widget-copy-button" { codeWidgets += 1 }
                        if cid.hasPrefix("copy-button-copy-button") ||
                            (cid.hasPrefix("code-widget-") && cid.contains("-code-widget-")) {
                            out.append(child)
                        } else if isInlineCopyButton(child) {
                            hasInlineTableCopy = true
                        }
                    } else if childRole == "AXGroup" || childRole == "AXScrollArea" {
                        collectWrappedReplyNodes(child, depth: depth + 1, into: &out)
                    }
                }
            }
            for element in rawBody {
                if label(element, "AXRole") == "AXGroup" {
                    var nested: [AXUIElement] = []
                    let previousCode = codeWidgets
                    collectWrappedReplyNodes(element, depth: 0, into: &nested)
                    let code = codeWidgets > previousCode
                    if !nested.isEmpty || code {
                        let description = label(element, "AXDescription")
                        if !description.isEmpty {
                            wrappers.append((expanded.count..<(expanded.count + nested.count), description, code))
                        }
                        expanded.append(contentsOf: nested)
                    } else {
                        expanded.append(element)
                    }
                } else {
                    expanded.append(element)
                }
            }
            body = expanded
        } else {
            body = rawBody
        }
        var roles: [String] = []
        var identifiers: [String] = hasInlineTableCopy ? ["copy-table-button"] : []
        var mediaURLs: [String] = []
        var areas: [(Int, AXUIElement, String)] = []
        let fragments = body.enumerated().map { index, element -> (text: String, markdown: String)? in
            let role: String
            let identifier: String
            let title: String
            let description: String
            let val: String
            let placeholder: String
            let children: [AXUIElement]
            if let values = batchAttrs(element, [
                "AXRole", "AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue", "AXChildren"
            ]) {
                role = values[0] as? String ?? ""
                identifier = values[1] as? String ?? ""
                title = values[2] as? String ?? ""
                description = values[3] as? String ?? ""
                val = values[4] as? String ?? ""
                placeholder = values[5] as? String ?? ""
                children = values[6] as? [AXUIElement] ?? []
            } else {
                role = label(element, "AXRole")
                guard !role.isEmpty else { return nil }
                identifier = label(element, "AXIdentifier")
                title = label(element, "AXTitle")
                description = label(element, "AXDescription")
                val = label(element, "AXValue")
                placeholder = label(element, "AXPlaceholderValue")
                children = attr(element, "AXChildren") as? [AXUIElement] ?? []
            }
            roles.append(role)
            identifiers.append(identifier)
            if role == "AXImage", let source = MarkdownReply.imageSource(attr(element, "AXURL")) {
                mediaURLs.append(source)
            }
            if role == "AXButton" {
                if identifier.hasPrefix("copy-button-copy-button") ||
                    (identifier.hasPrefix("code-widget-") && identifier.contains("-code-widget-")) {
                    return [description, val, placeholder].first { !$0.isEmpty }.map { ($0, $0) }
                }
            }
            guard ["AXTextArea", "AXStaticText"].contains(role) else { return nil }
            for child in children {
                let childRole = label(child, "AXRole")
                if !childRole.isEmpty { roles.append(childRole) }
                if childRole == "AXImage", let source = MarkdownReply.imageSource(attr(child, "AXURL")) {
                    mediaURLs.append(source)
                }
            }
            guard let text = [val, description, title].first(where: { !$0.isEmpty }) else {
                return nil
            }
            if role == "AXStaticText" && isGeminiTransientStatusText(text) {
                return nil
            }
            if role == "AXTextArea" { areas.append((index, element, text)) }
            let markdown: String
            if role == "AXStaticText",
               let complete = MarkdownReply.preferCompleteMarkdown(description, plain: text) {
                markdown = complete
            } else {
                markdown = text
            }
            return (text, markdown)
        }
        let visible = fragments.compactMap { $0 }
        var rawText = visible.map(\.text).joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        var formatted = fragments.map { $0?.markdown }
        for wrapper in wrappers.reversed() {
            let plain = fragments[wrapper.range].compactMap { $0?.text }.joined(separator: "\n")
            guard var md = AXMarkdown.matched(wrapper.description, plain: plain, hasCode: wrapper.code) else { continue }
            for (index, area, text) in areas where wrapper.range.contains(index) {
                if Date().timeIntervalSince1970 >= request.deadline || shouldYield() { break }
                if let rich = AXMarkdown.richText(area, matching: text) { md = AXMarkdown.enrich(md, attributed: rich) }
            }
            formatted.replaceSubrange(wrapper.range, with: [md])
        }
        let markdown = MarkdownReply.cleanAX(formatted.compactMap { $0 }.joined(separator: "\n"))
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if MarkdownReply.cleanAX(rawText).trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            rawText = markdown
        }
        guard !rawText.isEmpty || !mediaURLs.isEmpty else { return nil }
        let needsCopy = roles.contains("AXImage") ||
            ReplyBody.needsClipboardMarkdown(roles: roles, identifiers: identifiers, rawText: rawText)
        return ReadableReply(text: rawText, markdown: markdown, needsCopy: needsCopy, mediaURLs: mediaURLs)
    }

    func copiedReply(_ copy: AXUIElement, matching text: String?) -> (text: String, markdown: String?, mediaURLs: [String])? {
        let remaining = request.deadline - Date().timeIntervalSince1970
        guard remaining >= 2.0 else { return nil }
        func alnum(_ text: String) -> String {
            String(String.UnicodeScalarView(text.unicodeScalars.lazy.filter { CharacterSet.alphanumerics.contains($0) }))
        }
        func signature(_ text: String) -> String {
            String(alnum(text).prefix(32))
        }
        func matchesExpected(_ candidate: String, expected: String) -> Bool {
            if signature(candidate) == expected { return true }
            return expected.count >= 16 && alnum(candidate).contains(expected)
        }
        guard mayUseForeground else { return nil }
        let expected = text.map(signature)
        let board = NSPasteboard.general
        let prior = board.changeCount
        let original = preserveClipboard()
        let copyWait = min(4.0, max(1.5, remaining - 0.5))
        guard board.changeCount == prior,
              (try? press(copy, verifyEffect: expected != nil)) != nil,
              let change: Int = try? waitFor("clipboard_unavailable", "Gemini did not copy the response.", seconds: copyWait, {
                  board.changeCount != prior ? board.changeCount : nil
              }) else { return nil }
        defer { restoreClipboard(original, change: change) }
        let plain = board.string(forType: .string)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        guard expected.map({ matchesExpected(plain, expected: $0) }) != false,
              board.changeCount == change else { return nil }
        let referencePlain = plain.count >= (text ?? "").count ? plain : (text ?? plain)
        let html = board.string(forType: .html).flatMap(MarkdownReply.fromHTML).flatMap { formatted in
            if let expected, !matchesExpected(formatted.markdown ?? "", expected: expected) {
                return nil as (markdown: String?, mediaURLs: [String])?
            }
            let checkedMarkdown = MarkdownReply.preferCompleteMarkdown(formatted.markdown, plain: referencePlain)
            return (markdown: checkedMarkdown, mediaURLs: formatted.mediaURLs)
        }
        guard board.changeCount == change,
              expected.flatMap({ $0.isEmpty ? nil : $0 }) != nil || html != nil || (expected == nil && !plain.isEmpty),
              !plain.isEmpty || !(html?.mediaURLs ?? []).isEmpty else { return nil }
        let fallbackMarkdown: String? = (html?.markdown == nil && !plain.isEmpty && plain != (text ?? ""))
            ? MarkdownReply.preferCompleteMarkdown(plain, plain: referencePlain)
            : nil
        return (plain, html?.markdown ?? fallbackMarkdown, html?.mediaURLs ?? [])
    }


    var launchTime: TimeInterval? { app.launchDate?.timeIntervalSince1970 }

    func verifyNativeRecovery() throws {
        let result = try boundObservation(promptText: "", priorMatches: nil, canRevealReply: false)
        guard let expected = request.recoveryAfter, result?["recovery_tail"] as? String == expected else {
            throw BridgeError("recovery_tail_changed", "Gemini no longer shows the verified failed turn at the end of the task.")
        }
    }

    func verifyRecoveryTail(in items: [AXUIElement], prompt: String, until deadline: TimeInterval) throws {
        let changed = BridgeError("recovery_tail_changed", "Gemini no longer ends at the previous turn. The T3 turn was not resent.")
        for row in items.reversed() {
            guard Date().timeIntervalSince1970 < deadline else { throw changed }
            guard label(row, "AXRole") == "AXRow",
                  let heading = taskPromptHeading(in: row, until: deadline) else { continue }
            let samePreviousTurn = request.previousPromptID.map { label(heading, "AXIdentifier") == $0 }
                ?? request.previousPromptText.map { previous in labels(heading).contains { matchesBoundPromptText($0, prompt: previous) } }
                ?? false
            guard samePreviousTurn, !matchesBoundPrompt(heading, prompt: prompt),
                  Date().timeIntervalSince1970 < deadline else { throw changed }
            return
        }
        throw changed
    }

    func submissionAnchor(prompt: String, in items: [AXUIElement], until deadline: TimeInterval, assumeRows: Bool = false) throws -> [String: Any] {
        var matches = 0
        var firstHeading = true
        let headingKeys = ["AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue"]
        for item in items.reversed() {
            guard Date().timeIntervalSince1970 < deadline else {
                throw BridgeError("submission_baseline_unavailable", "Gemini did not expose the previous turn before sending.")
            }
            guard (assumeRows || label(item, "AXRole") == "AXRow"),
                  let heading = taskPromptHeading(in: item, until: deadline) else { continue }
            let fields = batchAttrs(heading, headingKeys)
            let id = fields.map { $0[0] as? String ?? "" } ?? label(heading, "AXIdentifier")
            let texts = fields.map { $0.dropFirst().compactMap { $0 as? String } } ?? labels(heading)
            if texts.contains(where: isNativeQuestionAnswerSummary) { continue }
            let isPromptMatch = !id.hasPrefix("sidebar.") && texts.contains { matchesBoundPromptText($0, prompt: prompt) }
            if firstHeading {
                if id.hasPrefix("userMessage."), id.count > "userMessage.".count,
                   !["userMessage.expandButton", "userMessage.expandButton-userMessage.expandButton"].contains(id) {
                    return ["previousPromptID": id]
                }
                if !isPromptMatch,
                   let text = texts.map(normalizedPrompt).first(where: { !$0.isEmpty }) {
                    return ["previousPromptText": text]
                }
                firstHeading = false
            }
            if isPromptMatch { matches += 1 }
        }
        guard Date().timeIntervalSince1970 < deadline else {
            throw BridgeError("submission_baseline_unavailable", "Gemini did not expose the previous turn before sending.")
        }
        return ["priorMatches": matches]
    }

    func turnFailure(in content: [AXUIElement], contentPairs: [(AXUIElement, String)]? = nil,
                     replyText: String?, title: String) -> [String: Any]? {
        let placeholder = replyText.flatMap { isGeminiFailurePlaceholder($0) ? $0 : nil }
        guard replyText == nil || placeholder != nil else { return nil }
        let rules = ConfirmationRules()
        let skipCardRoles: Set<String> = [
            "AXStaticText", "AXImage", "AXScrollBar", "AXLink", "AXHeading",
            "AXTextArea", "AXTextField", "AXCheckBox", "AXRadioButton",
            "AXProgressIndicator", "AXSplitter",
        ]
        var failedCards: [AXUIElement] = []
        var buttons: [AXUIElement] = []
        if let pairs = contentPairs {
            for (item, role) in pairs {
                guard !shouldYield(), Date().timeIntervalSince1970 < request.deadline else { break }
                if role == "AXButton" { buttons.append(item) }
                if !skipCardRoles.contains(role), label(item, "AXIdentifier") == ConfirmationRules.failedTurnID {
                    failedCards.append(item)
                }
            }
        } else {
            for item in content {
                guard !shouldYield(), Date().timeIntervalSince1970 < request.deadline else { break }
                if let vals = batchAttrs(item, ["AXRole", "AXIdentifier"]) {
                    let role = vals[0] as? String ?? ""
                    let id = vals[1] as? String ?? ""
                    if role == "AXButton" { buttons.append(item) }
                    if id == ConfirmationRules.failedTurnID { failedCards.append(item) }
                } else {
                    if label(item, "AXRole") == "AXButton" { buttons.append(item) }
                    if label(item, "AXIdentifier") == ConfirmationRules.failedTurnID { failedCards.append(item) }
                }
            }
        }
        let card = failedCards.first
        func hasRetry(in items: [AXUIElement], inFailedTurn: Bool, assumeButton: Bool = false) -> Bool {
            items.contains { item in
                guard !shouldYield(), Date().timeIntervalSince1970 < request.deadline else { return false }
                if !assumeButton, label(item, "AXRole") != "AXButton" { return false }
                if inFailedTurn {
                    if let vals = batchAttrs(item, ["AXIdentifier", "AXTitle", "AXDescription", "AXEnabled"]) {
                        return rules.isNativeRetry(
                            identifier: vals[0] as? String ?? "",
                            title: vals[1] as? String ?? "",
                            description: vals[2] as? String ?? "",
                            inFailedTurn: true,
                            enabled: vals[3] as? Bool
                        )
                    }
                    return rules.isNativeRetry(
                        identifier: label(item, "AXIdentifier"),
                        title: label(item),
                        description: label(item, "AXDescription"),
                        inFailedTurn: true,
                        enabled: attr(item, "AXEnabled") as? Bool
                    )
                }
                if let vals = batchAttrs(item, ["AXIdentifier", "AXEnabled"]) {
                    return rules.isNativeRetry(
                        identifier: vals[0] as? String ?? "",
                        title: "",
                        description: "",
                        inFailedTurn: false,
                        enabled: vals[1] as? Bool
                    )
                }
                return rules.isNativeRetry(
                    identifier: label(item, "AXIdentifier"),
                    title: "",
                    description: "",
                    inFailedTurn: false,
                    enabled: attr(item, "AXEnabled") as? Bool
                )
            }
        }
        let canRetry = hasRetry(in: buttons, inFailedTurn: false, assumeButton: true) ||
            (!failedCards.isEmpty && hasRetry(in: failedCards, inFailedTurn: true)) ||
            (card.map { hasRetry(in: nodesWithRoles($0, deadline: request.deadline, interrupted: shouldYield)
                                    .compactMap { $0.1 == "AXButton" ? $0.0 : nil },
                                 inFailedTurn: true, assumeButton: true) } ?? false)
        guard card != nil || canRetry || placeholder != nil else { return nil }
        var result: [String: Any] = [
            "status": canRetry ? "attention_required" : "task_failed",
            "window_title": title, "code": "gemini_turn_error",
            "detail": canRetry ? (placeholder ?? "Gemini displayed a native turn error.") :
                "Gemini reported an error and did not expose a native retry button for this turn."
        ]
        if canRetry { result["phase"] = "native_retry" }
        return result
    }

    func stoppedResponseFooter(in content: [AXUIElement]) -> AXUIElement? {
        content.last { element in
            label(element, "AXRole") == "AXStaticText" &&
                labels(element).contains(where: isGeminiStoppedResponseMarker)
        }
    }

    func isRowWaitingForInput(in content: [AXUIElement], contentPairs: [(AXUIElement, String)]? = nil) -> Bool {
        let rules = ConfirmationRules()
        let confirmIDs: Set<String> = [
            "tab_stop_允许", "tab_stop_取消", "tab_stop_继续", "tab_stop_提交",
            "tab_stop_始终允许", "tab_stop_允许一次", "tab_stop_一律允許", "tab_stop_允許一次",
            "tab_stop_Allow", "tab_stop_Always allow", "tab_stop_Always Allow",
            "tab_stop_Allow once", "tab_stop_Allow Once",
            "tab_stop_Cancel", "tab_stop_Deny", "tab_stop_Continue", "tab_stop_Submit",
        ]
        if let pairs = contentPairs {
            for (element, role) in pairs {
                if role == "AXStaticText" {
                    let texts = labels(element).filter { !$0.isEmpty }
                    if texts.contains(where: isGeminiWaitingForInputStatus) { return true }
                } else if role == "AXButton" {
                    let id: String
                    let title: String
                    let desc: String
                    let enabled: Bool?
                    if let values = batchAttrs(element, ["AXIdentifier", "AXTitle", "AXDescription", "AXEnabled"]) {
                        id = values[0] as? String ?? ""
                        title = values[1] as? String ?? ""
                        desc = values[2] as? String ?? ""
                        enabled = values[3] as? Bool
                    } else {
                        id = label(element, "AXIdentifier")
                        title = label(element, "AXTitle")
                        desc = label(element, "AXDescription")
                        enabled = attr(element, "AXEnabled") as? Bool
                    }
                    guard enabled != false else { continue }
                    if confirmIDs.contains(id) { return true }
                    if rules.action(title: title, description: desc, identifier: id, enabled: enabled) != nil {
                        return true
                    }
                }
            }
            return false
        }
        for element in content {
            let role: String
            let id: String
            let title: String
            let desc: String
            let valText: String?
            let enabled: Bool?
            if let values = batchAttrs(element, ["AXRole", "AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXEnabled"]) {
                role = values[0] as? String ?? ""
                id = values[1] as? String ?? ""
                title = values[2] as? String ?? ""
                desc = values[3] as? String ?? ""
                valText = values[4] as? String
                enabled = values[5] as? Bool
            } else {
                role = label(element, "AXRole")
                guard !role.isEmpty else { continue }
                id = label(element, "AXIdentifier")
                title = label(element, "AXTitle")
                desc = label(element, "AXDescription")
                valText = attr(element, "AXValue") as? String
                enabled = attr(element, "AXEnabled") as? Bool
            }
            if role == "AXStaticText" {
                let texts = [title, desc, valText ?? ""].filter { !$0.isEmpty }
                if texts.contains(where: isGeminiWaitingForInputStatus) { return true }
            } else if role == "AXButton" {
                guard enabled != false else { continue }
                if confirmIDs.contains(id) { return true }
                if rules.action(title: title, description: desc, identifier: id, enabled: enabled) != nil {
                    return true
                }
            }
        }
        return false
    }

    func isRowThinking(in content: [AXUIElement], contentPairs: [(AXUIElement, String)]? = nil) -> Bool {
        if let pairs = contentPairs {
            return pairs.contains { (element, role) in
                guard role == "AXHeading" || role == "AXStaticText" else { return false }
                return labels(element).contains(where: isGeminiThinkingStatus)
            }
        }
        return content.contains { element in
            let role = label(element, "AXRole")
            guard role == "AXHeading" || role == "AXStaticText" else { return false }
            return labels(element).contains(where: isGeminiThinkingStatus)
        }
    }

    func recordReplyMedia(_ urls: [String], conversationID: String?, in main: AXUIElement,
                                  result: inout [String: Any]) {
        guard !urls.isEmpty, let id = conversationID, id.hasPrefix("sidebar.conversation."),
              let marker = request.marker, !shouldYield(), let current = mainWindow(),
              CFEqual(current, main), isSelected(id, in: current, until: request.deadline, allowTitleFallback: true),
              !shouldYield() else { return }
        let source: [String: Any] = ["conversation_id": id, "task_marker": marker, "urls": urls]
        result["reply_media_source"] = source
    }

    func completedReply(_ copy: AXUIElement, readable reply: ReadableReply?,
                                conversationID: String?, in main: AXUIElement, done: Bool,
                                promptVerified: Bool = true, windowTitle: String? = nil) -> [String: Any]? {
        let canPressCopy = isResponseCopyButton(copy)
        let shouldCopy = reply == nil || reply!.needsCopy
        let copied: (text: String, markdown: String?, mediaURLs: [String])?
        if canPressCopy && shouldCopy && (reply != nil || (done && label(copy, "AXIdentifier") == "copy-button")),
           let id = conversationID, isSelected(id, in: main, allowTitleFallback: true) {
            copied = copiedReply(copy, matching: reply?.text)
        } else {
            copied = nil
        }
        guard let rawText = reply?.text ?? copied?.text else { return nil }
        let text = MarkdownReply.cleanAX(rawText).trimmingCharacters(in: .whitespacesAndNewlines)
        let mediaURLs = promptVerified ? (copied?.mediaURLs ?? []) + (reply?.mediaURLs ?? []) : []
        guard !text.isEmpty || !mediaURLs.isEmpty else { return nil }
        let resolvedTitle = windowTitle ?? label(main)
        if isGeminiFailurePlaceholder(text) {
            return turnFailure(in: [], replyText: text, title: resolvedTitle)
        }
        var completed: [String: Any] = ["status": "completed", "reply": text, "window_title": resolvedTitle]
        if let markdown = MarkdownReply.preferCompleteMarkdown(copied?.markdown ?? reply?.markdown, plain: text),
           markdown != text {
            completed["reply_markdown"] = markdown
        }
        recordReplyMedia(mediaURLs, conversationID: conversationID, in: main, result: &completed)
        return completed
    }

    func replyAfterAttachment(baseline: String, rows: [AXUIElement], in main: AXUIElement,
                                      until deadline: TimeInterval) throws -> [String: Any]? {
        var candidate: (AXUIElement, ReadableReply)?
        for row in rows.reversed() {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { return nil }
            let content = nodes(row, deadline: deadline, interrupted: shouldYield)
            try yieldToSubmission()
            guard let copy = content.last(where: { isResponseCopyButton($0) }), let reply = readableReply(content, copy: copy),
                  !isGeminiFailurePlaceholder(reply.text) else {
                if taskPromptHeading(in: row, until: deadline) != nil { return nil }
                continue
            }
            if replyFingerprint(reply.text) == baseline {
                return candidate.flatMap {
                    completedReply($0.0, readable: $0.1, conversationID: request.nativeConversationID,
                                   in: main, done: true, promptVerified: false)
                }
            }
            guard candidate == nil else { return nil }
            candidate = (copy, reply)
        }
        return nil
    }

    func recoveryGenerating(rows: ArraySlice<AXUIElement>, title: String, until deadline: TimeInterval) throws -> [String: Any] {
        var result: [String: Any] = ["status": "running", "phase": "recovery_waiting", "window_title": title]
        for row in rows {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { break }
            if let heading = taskPromptHeading(in: row, until: deadline) {
                if labels(heading).contains(where: isNativeQuestionAnswerSummary) { continue }
                break
            }
            let content = nodes(row, deadline: deadline, interrupted: shouldYield)
            guard !content.contains(where: { label($0, "AXIdentifier") == ConfirmationRules.failedTurnID }) else { continue }
            for element in content where label(element, "AXRole") == "AXStaticText" {
                guard label(element, "AXIdentifier").isEmpty else { continue }
                let text = normalizedPrompt(MarkdownReply.cleanAX(label(element, "AXValue")))
                guard text.count >= 12, !isGeminiFailurePlaceholder(text), !isGeminiTransientStatusText(text) else { continue }
                let sample: [String: Any] = ["prefix": replyFingerprint(String(text.prefix(12))), "chars": text.count]
                result["stream_sample"] = sample
            }
        }
        return result
    }

    func revealLatestReply(near prompt: AXUIElement, in window: AXUIElement) throws -> Bool {
        guard let id = request.nativeConversationID, isSelected(id, in: window, allowTitleFallback: true) else { return false }
        var element = prompt
        for _ in 0..<10 {
            try yieldToSubmission()
            if label(element, "AXRole") == "AXScrollArea",
               let scroll = asAXElement(attr(element, "AXVerticalScrollBar")),
               let value = attr(scroll, "AXValue") as? Double {
                let end = attr(scroll, "AXMaxValue") as? Double ?? 1
                guard value < end, isSelected(id, in: window, allowTitleFallback: true) else { return false }
                try yieldToSubmission()
                return AXUIElementSetAttributeValue(scroll, "AXValue" as CFString, NSNumber(value: end)) == .success
            }
            guard let parent = asAXElement(attr(element, "AXParent")) else { return false }
            element = parent
        }
        return false
    }

    func boundObservation(promptText: String, priorMatches: Int?, canRevealReply: Bool = true,
                                  marker: String? = nil, sidebarStatus: SidebarTaskStatus = .unlabelled,
                                  assumeSelected: Bool = false) throws -> [String: Any]? {
        guard let main = mainWindow() else { return nil }
        let deadline = request.deadline - 1.5
        if !assumeSelected, let id = request.nativeConversationID, !isSelected(id, in: main, until: deadline, allowTitleFallback: true) { return nil }
        let waiting = ["status": "result_unavailable", "detail": "Gemini did not finish exposing this turn before the read deadline."]
        var rows: [AXUIElement] = []
        var controls: [AXUIElement] = []
        var toolbarRoot: AXUIElement?
        var hasSheet = false
        queryStage = "bound_nodes"
        for (item, role) in nodesWithRoles(main, skipRows: true, deadline: deadline, interrupted: shouldYield) {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { return waiting }
            switch role {
            case "AXRow": rows.append(item)
            case "AXToolbar": if toolbarRoot == nil { toolbarRoot = item }
            case "AXSheet": hasSheet = true
            case "AXButton", "AXMenuItem", "AXRadioButton", "": controls.append(item)
            default: break
            }
        }
        queryStage = "bound_headings"
        typealias Heading = (identifier: String, texts: [String])
        var cachedHeadings: [Int: Heading?] = [:]
        func headingForRow(_ index: Int) -> Heading? {
            if let hit = cachedHeadings[index] { return hit }
            guard let element = taskPromptHeading(in: rows[index], until: deadline) else {
                cachedHeadings.updateValue(nil, forKey: index)
                return nil
            }
            let keys = ["AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue"]
            let fields = batchAttrs(element, keys)
            let identifier = fields.map { $0[0] as? String ?? "" } ?? label(element, "AXIdentifier")
            guard !identifier.hasPrefix("sidebar.") else {
                cachedHeadings.updateValue(nil, forKey: index)
                return nil
            }
            let texts = fields.map { $0.dropFirst().compactMap { $0 as? String } } ?? labels(element)
            let heading = (identifier, texts)
            cachedHeadings[index] = heading
            return heading
        }
        var matches = 0
        var promptIndex: Int?
        var latestPromptIndex: Int?
        let anchored = marker == nil && (request.previousPromptID != nil || request.previousPromptText != nil)
        var sawAnchor = !anchored
        var recovering = request.recoveryMarker != nil
        var unanchoredMatcher = UnanchoredPromptMatcher(
            priorMatches: priorMatches ?? 0,
            recoverUniquePrompt: request.recoverUniquePrompt == true,
            requireTrailing: request.requireTrailingPrompt == true || request.verifyDelivery == true
        )
        if !recovering, request.action == "query", request.mode == "task", let taskMarker = request.marker {
            let recoveryPrefix = String(taskMarker.dropLast()) + " recovery "
            for index in rows.indices.suffix(12).reversed() {
                try yieldToSubmission()
                guard Date().timeIntervalSince1970 < deadline else { return waiting }
                guard let heading = headingForRow(index),
                      !heading.texts.contains(where: isNativeQuestionAnswerSummary) else { continue }
                if heading.texts.contains(where: { $0.hasPrefix(recoveryPrefix) }) {
                    promptIndex = index
                    recovering = true
                    sawAnchor = true
                }
                break
            }
        }
        let fromTail = anchored || marker != nil || request.recoveryAfter != nil
        let scanBatches: [[Int]]
        if promptIndex != nil {
            scanBatches = []
        } else if fromTail {
            if request.recoverUniquePrompt != true && rows.count > 16 {
                scanBatches = [
                    Array(rows.indices.suffix(16).reversed()),
                    Array(rows.indices.dropLast(16).reversed()),
                ]
            } else {
                scanBatches = [Array(rows.indices.reversed())]
            }
        } else if (priorMatches ?? 0) == 0 && request.recoverUniquePrompt != true && rows.count > 32 {
            scanBatches = [Array(rows.indices.suffix(32))]
        } else {
            scanBatches = [Array(rows.indices)]
        }
        for (batchIndex, indices) in scanBatches.enumerated() {
            if batchIndex > 0 && (promptIndex != nil || sawAnchor || request.recoveryAfter != nil) {
                break
            }
            for index in indices {
                try yieldToSubmission()
                guard Date().timeIntervalSince1970 < deadline else { return waiting }
                guard let heading = headingForRow(index) else { continue }
                if let expected = request.recoveryAfter {
                    if heading.texts.contains(where: isNativeQuestionAnswerSummary) { continue }
                    guard heading.texts.contains(where: { !$0.isEmpty && replyFingerprint($0) == expected }) else { return nil }
                    promptIndex = index
                    break
                }
                if let marker {
                    if heading.texts.contains(where: { $0.hasPrefix(marker) }) {
                        promptIndex = index
                        break
                    }
                    continue
                }
                if anchored {
                    let matchesID = request.previousPromptID.map { heading.identifier == $0 } ?? false
                    let matchesText = request.previousPromptText.map { text in
                        heading.texts.contains { matchesBoundPromptText($0, prompt: text) }
                    } ?? false
                    if matchesID || matchesText {
                        sawAnchor = true
                        break
                    }
                }
                if heading.texts.contains(where: isNativeQuestionAnswerSummary) { continue }
                let matchesPrompt = heading.texts.contains { matchesBoundPromptText($0, prompt: promptText) }
                if anchored {
                    if latestPromptIndex == nil { latestPromptIndex = index }
                    if matchesPrompt {
                        promptIndex = index
                        matches += 1
                    }
                    continue
                }
                guard unanchoredMatcher.observe(index: index, matchesPrompt: matchesPrompt) else {
                    return nil
                }
                promptIndex = unanchoredMatcher.promptIndex
                matches = unanchoredMatcher.matches
            }
        }
        try yieldToSubmission()
        guard Date().timeIntervalSince1970 < deadline else { return waiting }
        let title = label(main)
        let recoverable = request.recoverUniquePrompt == true && matches == 1 && promptIndex == latestPromptIndex
        if request.verifyDelivery == true && !recovering && marker == nil {
            if anchored {
                guard matches == 1, promptIndex == latestPromptIndex else { return nil }
            } else {
                guard let priorMatches, matches > priorMatches, matches - priorMatches == 1 else { return nil }
            }
            guard sawAnchor || recoverable, promptIndex != nil else { return nil }
            if sidebarStatus == .running && !hasSheet {
                return ["status": "running", "phase": "generating", "window_title": title]
            }
        }
        let toolbar = toolbarRoot.map { nodes($0, deadline: deadline, interrupted: shouldYield) } ?? []
        let toolbarDone = button(toolbar, ["已完成", "Completed", "Done"]) != nil
        guard sawAnchor || recoverable, let promptIndex else {
            if let baseline = request.previousReplyHash,
               button(toolbar, ["失败", "任务失败", "Failed", "Canceled", "Cancelled", "已取消"]) == nil,
               button(controls, ["stop_button"]) == nil,
               !hasSheet {
                return try replyAfterAttachment(baseline: baseline, rows: rows, in: main, until: deadline)
            }
            return nil
        }
        let failed = button(toolbar, ["失败", "任务失败", "Failed", "Canceled", "Cancelled", "已取消"])
        func recoverableFailure(_ failure: [String: Any]) throws -> [String: Any] {
            guard request.mode == "task", request.conversationID != nil else { return failure }
            for index in rows.indices.dropFirst(promptIndex).reversed() {
                try yieldToSubmission()
                guard Date().timeIntervalSince1970 < deadline else { return waiting }
                guard let heading = headingForRow(index),
                      let text = heading.texts.first(where: { !$0.isEmpty }),
                      !isNativeQuestionAnswerSummary(text) else { continue }
                guard index == promptIndex else { return failure }
                var result = failure
                result["recovery_tail"] = replyFingerprint(text)
                return result
            }
            return failure
        }
        if hasSheet {
            return ["status": "attention_required", "window_title": title]
        }
        if button(controls, ["stop_button"]) != nil {
            if recovering {
                return try recoveryGenerating(rows: rows.dropFirst(promptIndex + 1), title: title, until: deadline)
            }
            return ["status": "running", "window_title": title]
        }
        let promptPairs = nodesWithRoles(rows[promptIndex], deadline: deadline, interrupted: shouldYield)
        let promptError = turnFailure(in: promptPairs.map { $0.0 }, contentPairs: promptPairs, replyText: nil, title: title)
        try yieldToSubmission()
        guard Date().timeIntervalSince1970 < deadline else { return waiting }
        if let promptError, promptError["phase"] as? String == "native_retry" { return try recoverableFailure(promptError) }
        queryStage = "bound_rows"
        var hasInitialError = promptError != nil
        var signals: [TurnRowSignal] = []
        var rowMeta: [(sourceRowIndex: Int, footer: AXUIElement?, reply: ReadableReply?, failure: [String: Any]?)] = []
        var continuation: (index: Int, prompt: String)?
        for index in rows.indices.dropFirst(promptIndex + 1) {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { return waiting }
            if let heading = headingForRow(index) {
                if heading.texts.contains(where: isNativeQuestionAnswerSummary) {
                    hasInitialError = false
                    signals.removeAll()
                    rowMeta.removeAll()
                    continue
                }
                let soFar = TurnStateClassifier.classify(
                    rows: signals, sidebarStatus: sidebarStatus, toolbarDone: toolbarDone,
                    allowScrollReveal: request.allowScrollReveal == true, hasInitialError: hasInitialError
                )
                if soFar.done, soFar.artifactOnly, let cue = heading.texts.map(normalizedPrompt).first(where: { !$0.isEmpty }),
                   ["继续", "Continue"].contains(cue) {
                    continuation = (index, cue)
                }
                break
            }
            let contentPairs = nodesWithRoles(rows[index], deadline: deadline, interrupted: shouldYield)
            let content = contentPairs.map { $0.0 }
            let rowButtons = contentPairs.compactMap { ($0.1 == "AXButton" || $0.1.isEmpty) ? $0.0 : nil }
            try yieldToSubmission()
            let copy = rowButtons.last { isResponseCopyButton($0) }
            if copy == nil && isRowWaitingForInput(in: content, contentPairs: contentPairs) {
                let failure = turnFailure(in: content, contentPairs: contentPairs, replyText: nil, title: title)
                try yieldToSubmission()
                guard Date().timeIntervalSince1970 < deadline else { return waiting }
                signals.append(TurnRowSignal(
                    hasFailure: failure != nil, isWaitingForInput: failure == nil, isThinking: false,
                    hasCopyButton: false, hasExplicitStoppedMarker: false, hasReadableReply: false, hasArtifactPreview: false
                ))
                rowMeta.append((sourceRowIndex: index, footer: nil, reply: nil, failure: failure))
                continue
            }
            let stopped = copy == nil ? stoppedResponseFooter(in: content) : nil
            let replyFooter = copy ?? stopped
            let canFastCopy = mayUseForeground && (sidebarStatus != .running && sidebarStatus != .attention) &&
                (sidebarStatus.hasResult || toolbarDone) &&
                copy != nil && label(copy!, "AXIdentifier") == "copy-button" &&
                content.count > 40
            let reply = canFastCopy ? nil : replyFooter.flatMap { readableReply(content, copy: $0) }
            let failure = turnFailure(in: content, contentPairs: contentPairs, replyText: reply?.text, title: title)
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { return waiting }
            let thinking = copy == nil && stopped == nil && failure == nil ? isRowThinking(in: content, contentPairs: contentPairs) : false
            let artifact = copy != nil && reply == nil ? (button(rowButtons, ["复制你的本地文件预览图"]) != nil) : false
            signals.append(TurnRowSignal(
                hasFailure: failure != nil, isWaitingForInput: false, isThinking: thinking,
                hasCopyButton: copy != nil, hasExplicitStoppedMarker: stopped != nil,
                hasReadableReply: reply != nil, hasArtifactPreview: artifact
            ))
            rowMeta.append((sourceRowIndex: index, footer: replyFooter, reply: reply, failure: failure))
        }
        let classified = TurnStateClassifier.classify(
            rows: signals, sidebarStatus: sidebarStatus, toolbarDone: toolbarDone,
            allowScrollReveal: request.allowScrollReveal == true, hasInitialError: hasInitialError
        )
        let done = classified.done
        switch classified.outcome {
        case .failure:
            if let failure = rowMeta.reversed().compactMap(\.failure).first ?? (hasInitialError ? promptError : nil) {
                return try recoverableFailure(failure)
            }
        case .stoppedEmpty:
            return [
                "status": "task_failed",
                "window_title": title,
                "code": "gemini_turn_stopped",
                "detail": "Gemini stopped responding before producing a reply."
            ]
        case .completed(let rowIndex, _):
            if request.recoveryAfter != nil { return nil }
            if let failed {
                return ["status": "task_failed", "window_title": title,
                        "detail": labels(failed).filter { !$0.isEmpty }.joined(separator: " ")]
            }
            let meta = rowMeta[rowIndex]
            if let footer = meta.footer {
                if let result = completedReply(footer, readable: meta.reply,
                                               conversationID: request.nativeConversationID, in: main, done: done, windowTitle: title) {
                    return result
                }
                if meta.reply == nil,
                   let fallbackContent = rows.indices.contains(meta.sourceRowIndex) ? nodes(rows[meta.sourceRowIndex], deadline: deadline, interrupted: shouldYield) : nil,
                   let fallbackReply = readableReply(fallbackContent, copy: footer),
                   let result = completedReply(footer, readable: fallbackReply,
                                               conversationID: request.nativeConversationID, in: main, done: done, windowTitle: title) {
                    return result
                }
            }
        case .waitingForInput:
            if request.recoveryAfter != nil { return nil }
            if let failed {
                return ["status": "task_failed", "window_title": title,
                        "detail": labels(failed).filter { !$0.isEmpty }.joined(separator: " ")]
            }
            if let card = try taskInputCard(in: main, preferredContainers: Array(rows.suffix(4))) {
                return taskInputPayload(card)
            }
            return ["status": "running", "phase": "waiting_for_input", "window_title": title]
        case .thinking:
            if request.recoveryAfter != nil { return nil }
            if let failed {
                return ["status": "task_failed", "window_title": title,
                        "detail": labels(failed).filter { !$0.isEmpty }.joined(separator: " ")]
            }
            return ["status": "running", "phase": "generating", "window_title": title]
        case .sidebarAttention:
            if request.recoveryAfter != nil { return nil }
            if let failed {
                return ["status": "task_failed", "window_title": title,
                        "detail": labels(failed).filter { !$0.isEmpty }.joined(separator: " ")]
            }
            if let card = try taskInputCard(in: main, preferredContainers: Array(rows.suffix(4))) {
                return taskInputPayload(card)
            }
            return ["status": "attention_required", "phase": "sidebar_attention", "window_title": title]
        case .idle:
            if request.recoveryAfter != nil { return nil }
            if let failed {
                return ["status": "task_failed", "window_title": title,
                        "detail": labels(failed).filter { !$0.isEmpty }.joined(separator: " ")]
            }
        }
        if let continuation {
            for row in rows.dropFirst(continuation.index + 1) {
                try yieldToSubmission()
                guard Date().timeIntervalSince1970 < deadline else { return waiting }
                if taskPromptHeading(in: row, until: deadline) != nil { break }
                let content = nodes(row, deadline: deadline, interrupted: shouldYield)
                guard !isRowWaitingForInput(in: content), !isRowThinking(in: content),
                      let replyFooter = content.last(where: { isResponseCopyButton($0) }) ??
                        stoppedResponseFooter(in: content),
                      let reply = readableReply(content, copy: replyFooter),
                      turnFailure(in: content, replyText: reply.text, title: title) == nil,
                      var result = completedReply(replyFooter, readable: reply, conversationID: request.nativeConversationID,
                                                  in: main, done: done) else { continue }
                let markdown = result["reply_markdown"] as? String ?? reply.markdown
                result["reply_markdown"] = "> 来自 Gemini 原生会话的「\(continuation.prompt)」续接。\n\n" + markdown
                result["reply_to_native_prompt"] = continuation.prompt
                return result
            }
        }
        if done || request.allowScrollReveal == true {
            if canRevealReply, deadline - Date().timeIntervalSince1970 > 5,
               try revealLatestReply(near: rows[promptIndex], in: main) {
                sleepBriefly()
                if let revealed = try boundObservation(promptText: promptText, priorMatches: priorMatches,
                                                       canRevealReply: false, marker: marker,
                                                       sidebarStatus: sidebarStatus) {
                    return revealed
                }
            }
            if done {
                return ["status": "result_unavailable", "phase": "completed_reply_unavailable",
                        "detail": "Gemini marked this task completed, but the reply was not readable."]
            }
        }
        return ["status": "running", "phase": "idle_without_reply", "window_title": title]
    }

    func observation(marker: String) -> [String: Any]? {
        guard let main = mainWindow() else { return nil }
        let selected: String?
        if let id = request.nativeConversationID {
            guard isSelected(id, in: main, until: request.deadline, allowTitleFallback: true) else { return nil }
            selected = id
        } else {
            selected = selectedConversation(main).map { label($0, "AXIdentifier") }
        }
        let pairs = nodesWithRoles(main, deadline: request.deadline, interrupted: shouldYield)
        guard !shouldYield(), Date().timeIntervalSince1970 < request.deadline,
              let promptIndex = pairs.firstIndex(where: { isPrompt($0.0, marker: marker, role: $0.1) }) else { return nil }
        let items = pairs.map { $0.0 }
        let toolbar = pairs.first { $0.1 == "AXToolbar" }.map {
            nodes($0.0, deadline: request.deadline, interrupted: shouldYield)
        } ?? []
        let failed = button(toolbar, ["失败", "任务失败", "Failed", "Canceled", "Cancelled", "已取消"])
        let complete = button(toolbar, ["已完成", "Completed", "Done"])
        let stop = pairs.first {
            $0.1 == "AXButton" && !shouldYield() && Date().timeIntervalSince1970 < request.deadline &&
                isMatchingButton($0.0, ["stop_button"])
        }
        let prompt = items[promptIndex]
        // Older virtualized rows can omit AXParent even when they remain in AXChildren.
        let promptRow = ancestorRow(prompt) ?? pairs[..<promptIndex].reversed().first { candidate in
            candidate.1 == "AXRow" && nodesWithRoles(candidate.0, deadline: request.deadline, interrupted: shouldYield)
                .contains { isPrompt($0.0, marker: marker, role: $0.1) }
        }?.0
        let tail = items.dropFirst(promptIndex + 1)
        let nextPrompt = tail.indices.first { index in
            guard !shouldYield(), Date().timeIntervalSince1970 < request.deadline else { return true }
            let (item, role) = pairs[index]
            return isPrompt(item, marker: "[Gemini Bridge ", role: role) ||
                (label(item, "AXIdentifier").hasPrefix("userMessage.") &&
                    !labels(item).contains(where: isNativeQuestionAnswerSummary))
        }
        guard !shouldYield(), Date().timeIntervalSince1970 < request.deadline else { return nil }
        let turnItems = nextPrompt.map { tail[..<$0] } ?? tail
        let copy = turnItems.last { item in
            guard isResponseCopyButton(item), let row = ancestorRow(item) else { return false }
            return promptRow.map { !CFEqual($0, row) } ?? false
        }
        let title = label(main)
        let turnSlice = Array(turnItems)
        let rowWaiting = stop == nil && isRowWaitingForInput(in: turnSlice)
        let stoppedFooter = stop == nil && copy == nil && request.mode == "task" && !rowWaiting
            ? stoppedResponseFooter(in: turnSlice)
            : nil
        let stoppedRowNodes = stoppedFooter.flatMap(ancestorRow).map {
            nodes($0, deadline: request.deadline, interrupted: shouldYield)
        }
        let stoppedWaiting = stoppedRowNodes.map { isRowWaitingForInput(in: $0) } ?? false
        let stoppedReply = (stoppedWaiting ? nil : stoppedFooter).flatMap { footer in
            stoppedRowNodes.flatMap { readableReply($0, copy: footer) }
        }
        let copyRow = stop == nil && request.mode == "task"
            ? copy.flatMap(ancestorRow).map { nodes($0, deadline: request.deadline, interrupted: shouldYield) }
            : nil
        let taskReply = copy.flatMap { control in copyRow.flatMap { readableReply($0, copy: control) } }
        let chatReply = request.mode != "task" && stop == nil && failed == nil && !rowWaiting &&
            (complete != nil || request.mode == "chat" || request.conversationID != nil) ? copy.flatMap(replyText) : nil
        var result: [String: Any] = ["status": "running", "window_title": title]
        if stop == nil, let failure = turnFailure(in: copyRow ?? stoppedRowNodes ?? turnSlice,
                                                  replyText: request.mode == "task" ? (taskReply?.text ?? stoppedReply?.text) : chatReply?.text,
                                                  title: title) {
            result = failure
        } else if failed != nil {
            result["status"] = "task_failed"
            result["detail"] = failed.map { labels($0).filter { !$0.isEmpty }.joined(separator: " ") }
        } else if stop == nil && rowWaiting {
            result["phase"] = "waiting_for_input"
        } else if stop == nil && stoppedFooter != nil && !stoppedWaiting && request.mode == "task" {
            if let reply = stoppedReply {
                let cleanText = MarkdownReply.cleanAX(reply.text).trimmingCharacters(in: .whitespacesAndNewlines)
                if !cleanText.isEmpty {
                    result["status"] = "completed"
                    result["reply"] = cleanText
                    if let completeMarkdown = MarkdownReply.preferCompleteMarkdown(reply.markdown, plain: cleanText),
                       completeMarkdown != cleanText {
                        result["reply_markdown"] = completeMarkdown
                    }
                    recordReplyMedia(reply.mediaURLs, conversationID: selected, in: main, result: &result)
                } else {
                    result = [
                        "status": "task_failed",
                        "window_title": title,
                        "code": "gemini_turn_stopped",
                        "detail": "Gemini stopped responding before producing a reply."
                    ]
                }
            } else {
                result = [
                    "status": "task_failed",
                    "window_title": title,
                    "code": "gemini_turn_stopped",
                    "detail": "Gemini stopped responding before producing a reply."
                ]
            }
        } else if stop == nil && (complete != nil || ((request.mode == "chat" || request.conversationID != nil) && copy != nil)) {
            if request.mode == "task", let copy,
               let completed = completedReply(copy, readable: taskReply, conversationID: selected,
                                              in: main, done: complete != nil) {
                result = completed
            } else if let reply = chatReply {
                result["status"] = "completed"
                result["reply"] = reply.text
                if let markdown = reply.markdown, markdown != reply.text { result["reply_markdown"] = markdown }
                recordReplyMedia(reply.mediaURLs, conversationID: selected, in: main, result: &result)
            } else {
                result["status"] = "result_unavailable"
                result["detail"] = "Gemini marked the task completed but no readable response was exposed. Query again."
            }
        } else {
            result["phase"] = toolbar.compactMap {
                labels($0).first { ["正在启动", "Starting", "正在运行", "Running"].contains($0) }
            }.first ?? "generating"
            if let modal = pairs.first(where: { $0.1 == "AXSheet" })?.0 {
                result["status"] = "attention_required"
                result["detail"] = nodesWithRoles(modal, deadline: request.deadline, interrupted: shouldYield)
                    .filter { $0.1 == "AXStaticText" }.flatMap { labels($0.0) }.filter { !$0.isEmpty }.joined(separator: "\n")
            }
        }
        if request.captureConversation == true {
            guard let selected, conversationSearchRowID(for: selected) != nil,
                  let latest = mainWindow(), CFEqual(main, latest), isSelected(selected, in: latest) else { return nil }
            result["new_conversation_id"] = selected
        }
        return result
    }

    func ancestorRow(_ element: AXUIElement) -> AXUIElement? {
        var current = element
        for _ in 0..<12 {
            if label(current, "AXRole") == "AXRow" { return current }
            guard let parent = asAXElement(attr(current, "AXParent")) else { break }
            current = parent
        }
        return nil
    }

    func replyText(_ copy: AXUIElement) -> (text: String, markdown: String?, mediaURLs: [String])? {
        var descriptions: [String] = []
        var fragments: [String] = []
        var roles: [String] = []
        var identifiers: [String] = []
        var mediaURLs: [String] = []
        let collectAttrs = ["AXRole", "AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXChildren"] as CFArray
        func collect(_ element: AXUIElement, depth: Int = 0) {
            guard depth < 28 else { return }
            var raw: CFArray?
            guard AXUIElementCopyMultipleAttributeValues(element, collectAttrs, [], &raw) == .success,
                  let fields = raw as? [Any], fields.count == 6 else { return }
            let role = fields[0] as? String ?? ""
            let identifier = fields[1] as? String ?? ""
            roles.append(role)
            identifiers.append(identifier)
            guard !["AXButton", "AXMenuButton", "AXMenu", "AXToolbar", "AXScrollBar", "AXSplitter"].contains(role) else { return }
            if role == "AXImage" {
                if let source = MarkdownReply.imageSource(attr(element, "AXURL")) {
                    mediaURLs.append(source)
                }
                return
            }
            if role == "AXGroup", let description = fields[3] as? String, !description.isEmpty {
                descriptions.append(description)
            }
            if role == "AXStaticText" || role == "AXTextArea" {
                let candidates = [fields[4] as? String, fields[3] as? String, fields[2] as? String]
                    .compactMap { $0 }
                if let content = candidates.first(where: { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }) {
                    if !isGeminiTransientStatusText(content) {
                        fragments.append(content)
                    }
                    return
                }
            }
            for child in fields[5] as? [AXUIElement] ?? [] { collect(child, depth: depth + 1) }
        }
        if let row = ancestorRow(copy) { collect(row) }
        let axText = fragments.isEmpty ? nil : fragments.joined(separator: "\n")
        let needsCopy = roles.contains("AXImage") ||
            ReplyBody.needsClipboardMarkdown(roles: roles, identifiers: identifiers, rawText: axText ?? "")
        let copied = app.isActive && needsCopy ? copiedReply(copy, matching: axText) : nil
        let text = MarkdownReply.cleanAX(copied?.text ?? axText ?? "")
        mediaURLs = (copied?.mediaURLs ?? []) + mediaURLs
        let md = copied?.markdown ?? descriptions.lazy.compactMap {
            AXMarkdown.matched($0, plain: text, hasCode: false)
        }.first
        return text.isEmpty && mediaURLs.isEmpty ? nil : (text, md, mediaURLs)
    }

    struct TaskInputCard {
        let submit: AXUIElement?
        let nextButton: AXUIElement?
        let skipButton: AXUIElement?
        let question: String
        let choices: [(text: String, button: AXUIElement)]
        let multiSelect: Bool
        let textField: AXUIElement?
        var options: [String] { choices.map(\.text) }
        var isTextMode: Bool { choices.isEmpty && textField != nil }
        var allowsCustomText: Bool { !choices.isEmpty && textField != nil }
    }

    func taskInputPayload(_ card: TaskInputCard) -> [String: Any] {
        var payload: [String: Any] = [
            "status": "attention_required",
            "phase": "user_input_required",
            "input_question": card.question,
            "input_options": card.options,
            "input_multi_select": card.multiSelect,
        ]
        if card.isTextMode {
            payload["input_text_mode"] = true
        }
        if card.allowsCustomText {
            payload["input_allows_custom_text"] = true
        }
        if card.skipButton != nil {
            payload["input_can_skip"] = true
        }
        return payload
    }

    private func normalizedActionLabel(_ raw: String) -> String {
        var text = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let shortcutSuffixes = [
            "，键盘快捷键为 command return",
            ", keyboard shortcut command return",
            ", keyboard shortcut is command return",
        ]
        for suffix in shortcutSuffixes where text.hasSuffix(suffix) {
            text = String(text.dropLast(suffix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return text
    }

    private func isTaskInputSubmitButton(_ element: AXUIElement, identifier id: String, requireEnabled: Bool = false) -> Bool {
        if requireEnabled, (attr(element, "AXEnabled") as? Bool) == false { return false }
        let lowerID = id.lowercased()
        if ["tab_stop_提交", "tab_stop_submit", "tab_stop_下一步", "tab_stop_next"].contains(lowerID) {
            return true
        }
        if lowerID.hasPrefix("sidebar.") || ["copy-button", "stop_button", "tab_stop_model_selector"].contains(lowerID) {
            return false
        }
        let submitLabels: Set<String> = ["提交", "submit", "下一步", "next"]
        return labels(element).contains { submitLabels.contains(normalizedActionLabel($0)) }
    }

    private func isTaskInputSkipButton(_ element: AXUIElement, identifier id: String) -> Bool {
        let lowerID = id.lowercased()
        if ["tab_stop_跳过", "tab_stop_跳過", "tab_stop_skip"].contains(lowerID) {
            return true
        }
        if lowerID.hasPrefix("sidebar.") || ["copy-button", "stop_button", "tab_stop_model_selector"].contains(lowerID) {
            return false
        }
        let skipLabels: Set<String> = ["跳过", "跳過", "skip"]
        return labels(element).contains { skipLabels.contains(normalizedActionLabel($0)) }
    }

    private func isTaskInputNextQuestionButton(_ element: AXUIElement, identifier id: String) -> Bool {
        let lowerID = id.lowercased()
        if lowerID.hasPrefix("sidebar.") || ["copy-button", "stop_button", "tab_stop_model_selector"].contains(lowerID) {
            return false
        }
        let nextLabels: Set<String> = ["下一个问题", "下一個問題", "next question"]
        return labels(element).contains { nextLabels.contains(normalizedActionLabel($0)) }
    }

    private func isClarifyingQuestionsContainer(_ element: AXUIElement) -> Bool {
        let desc = label(element, "AXDescription").lowercased()
        return desc.contains("clarifying questions") || desc.contains("澄清问题") || desc.contains("澄清問題")
    }

    private func isCardTextField(_ element: AXUIElement, role: String) -> Bool {
        guard role == "AXTextField" || role == "AXTextArea" else { return false }
        let id = label(element, "AXIdentifier")
        if ["gemini_search_text_field", "settings_search_field"].contains(id) { return false }
        let names = labels(element)
        if names.contains(where: { chatComposerNames.contains($0) || taskComposerNames.contains($0) }) {
            return false
        }
        return (attr(element, "AXEnabled") as? Bool) != false
    }

    private func parseTaskInputContainer(_ container: AXUIElement, deadline: TimeInterval) throws -> TaskInputCard? {
        var headings: [String] = []
        var questionTexts: [String] = []
        var numberedChoices: [(text: String, button: AXUIElement, role: String)] = []
        var fallbackChoices: [(text: String, button: AXUIElement, role: String)] = []
        var fallbackSeen = Set<String>()
        var numbers = Set<Int>()
        var textField: AXUIElement?
        var submitButton: AXUIElement?
        var nextButton: AXUIElement?
        var skipButton: AXUIElement?
        let isClarifyingGroup = isClarifyingQuestionsContainer(container)
        let excludedLabels: Set<String> = [
            "提交", "submit", "下一步", "next", "上一步", "back", "跳过", "跳過", "skip",
            "取消", "cancel", "关闭", "關閉", "close",
            "上一个问题", "上一個問題", "previous question",
            "下一个问题", "下一個問題", "next question",
        ]
        for element in nodes(container, skipRows: false, deadline: deadline, interrupted: shouldYield) {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { return nil }
            let role = label(element, "AXRole")
            if role == "AXHeading" {
                if let heading = labels(element).map({ $0.trimmingCharacters(in: .whitespacesAndNewlines) }).first(where: {
                    !$0.isEmpty
                }), !headings.contains(heading) {
                    headings.append(heading)
                }
            }
            if role == "AXStaticText" {
                for text in labels(element)
                    .map({ $0.trimmingCharacters(in: .whitespacesAndNewlines) })
                    where !text.isEmpty
                        && !isGeminiTransientStatusText(text)
                        && text.range(of: #"^\d+,\s+\S"#, options: .regularExpression) == nil
                        && !questionTexts.contains(text) {
                    questionTexts.append(text)
                }
            }
            if textField == nil, isCardTextField(element, role: role) {
                textField = element
            }
            if role == "AXButton" {
                let id = label(element, "AXIdentifier")
                if submitButton == nil, isTaskInputSubmitButton(element, identifier: id) {
                    submitButton = element
                    continue
                }
                if skipButton == nil, isTaskInputSkipButton(element, identifier: id) {
                    skipButton = element
                    continue
                }
                if nextButton == nil, isTaskInputNextQuestionButton(element, identifier: id) {
                    nextButton = element
                    continue
                }
            }
            if ["AXButton", "AXCheckBox", "AXRadioButton"].contains(role) {
                let candidateLabels = labels(element).map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
                if let option = candidateLabels.first(where: {
                    $0.range(of: #"^\d+,\s+\S"#, options: .regularExpression) != nil
                }), let number = option.split(separator: ",", maxSplits: 1).first.flatMap({ Int($0) }) {
                    if numbers.insert(number).inserted {
                        numberedChoices.append((option, element, role))
                    }
                } else if let text = candidateLabels.first,
                          !excludedLabels.contains(normalizedActionLabel(text)),
                          (role == "AXCheckBox" || role == "AXRadioButton" || inputChoiceSelected(element) != nil),
                          fallbackSeen.insert(text).inserted {
                    fallbackChoices.append((text, element, role))
                }
            }
        }
        try yieldToSubmission()
        guard isClarifyingGroup || submitButton != nil || skipButton != nil || nextButton != nil else { return nil }
        let selectedItems: [(text: String, button: AXUIElement, role: String)]
        let useNumbered = numberedChoices.count >= 2 && numbers == Set(1...numberedChoices.count)
        if useNumbered {
            selectedItems = numberedChoices
        } else if fallbackChoices.count >= 2 {
            selectedItems = fallbackChoices
        } else {
            selectedItems = []
        }
        guard !selectedItems.isEmpty || textField != nil else { return nil }
        let choices: [(text: String, button: AXUIElement)] = selectedItems.map { ($0.text, $0.button) }
        var question = ""
        if headings.count == 1, let heading = headings.first {
            let optionLabels = choices.map { choice -> String in
                if useNumbered, let tail = choice.text.split(separator: ",", maxSplits: 1).dropFirst().first {
                    return tail.trimmingCharacters(in: .whitespaces)
                }
                return choice.text.trimmingCharacters(in: .whitespaces)
            }
            var trimmed = heading
            for sep in [", ", "，"] {
                let suffix = sep + optionLabels.joined(separator: sep)
                if trimmed.hasSuffix(suffix) {
                    trimmed = String(trimmed.dropLast(suffix.count))
                    break
                }
            }
            question = trimmed
        }
        if question.isEmpty {
            question = headings.first ?? questionTexts.first ?? ""
        }
        guard !question.isEmpty else { return nil }
        let multiHints = ["多选", "可多选", "选择所有适用", "选择适用项", "多项选择", "多選", "可多選", "多項選擇",
                          "select all", "choose all", "select multiple", "choose multiple",
                          "multi-select", "all that apply"]
        let allText = (headings + questionTexts).joined(separator: " ").lowercased()
        let hasCheckBox = selectedItems.contains(where: { $0.role == "AXCheckBox" })
        let allRadioButtons = !selectedItems.isEmpty && selectedItems.allSatisfy { $0.role == "AXRadioButton" }
        let multiSelect = !selectedItems.isEmpty && (
            hasCheckBox || (!allRadioButtons && multiHints.contains(where: { allText.contains($0) }))
        )
        return TaskInputCard(submit: submitButton, nextButton: nextButton, skipButton: skipButton,
                             question: question, choices: choices,
                             multiSelect: multiSelect, textField: textField)
    }

    private func findTaskInputCard(roots: [AXUIElement], deadline: TimeInterval) throws -> TaskInputCard? {
        var containers = roots
        var index = 0
        var directGroups: [AXUIElement] = []
        var anchorButtons: [AXUIElement] = []
        while index < containers.count, Date().timeIntervalSince1970 < deadline {
            try yieldToSubmission()
            let element = containers[index]
            index += 1
            var raw: CFArray?
            guard AXUIElementCopyMultipleAttributeValues(element, ["AXRole", "AXIdentifier", "AXDescription", "AXChildren"] as CFArray,
                                                        [], &raw) == .success,
                  let fields = raw as? [Any], fields.count == 4, let role = fields[0] as? String else { continue }
            let id = fields[1] as? String ?? ""
            if role == "AXOutline" || id == "sidebar" { continue }
            if role == "AXGroup" {
                let desc = (fields[2] as? String ?? "").lowercased()
                if desc.contains("clarifying questions") || desc.contains("澄清问题") || desc.contains("澄清問題") {
                    directGroups.append(element)
                    continue
                }
            }
            if role == "AXButton",
               (isTaskInputSubmitButton(element, identifier: id)
                || isTaskInputSkipButton(element, identifier: id)
                || isTaskInputNextQuestionButton(element, identifier: id)) {
                anchorButtons.append(element)
                continue
            }
            if ["AXWindow", "AXGroup", "AXSplitGroup", "AXUnknown", "AXScrollArea", "AXRow", "AXList", "AXTable"].contains(role),
               let children = fields[3] as? [AXUIElement] {
                containers.append(contentsOf: children)
            }
        }
        var checked: [AXUIElement] = []
        func alreadyChecked(_ candidate: AXUIElement) -> Bool {
            if checked.contains(where: { CFEqual($0, candidate) }) { return true }
            checked.append(candidate)
            return false
        }
        for group in directGroups.reversed() {
            guard Date().timeIntervalSince1970 < deadline else { break }
            if alreadyChecked(group) { continue }
            if let card = try parseTaskInputContainer(group, deadline: deadline) {
                return card
            }
        }
        for anchor in anchorButtons.reversed() {
            var ancestor = asAXElement(attr(anchor, "AXParent"))
            for _ in 0..<6 {
                guard let container = ancestor, Date().timeIntervalSince1970 < deadline else { break }
                let role = label(container, "AXRole")
                if ["AXWindow", "AXScrollArea", "AXSplitGroup", "AXOutline"].contains(role) { break }
                if !alreadyChecked(container),
                   let card = try parseTaskInputContainer(container, deadline: deadline) {
                    return card
                }
                ancestor = asAXElement(attr(container, "AXParent"))
            }
        }
        return nil
    }

    func taskInputCard(in window: AXUIElement, preferredContainers: [AXUIElement] = []) throws -> TaskInputCard? {
        let deadline = min(request.deadline, Date().timeIntervalSince1970 + 5)
        if !preferredContainers.isEmpty,
           let card = try findTaskInputCard(roots: preferredContainers, deadline: deadline) {
            return card
        }
        return try findTaskInputCard(roots: [window], deadline: deadline)
    }

    func inputChoiceSelected(_ choice: AXUIElement) -> Bool? {
        let role = label(choice, "AXRole")
        let valueNumber = (attr(choice, "AXValue") as? NSNumber)?.intValue
        let valueString = label(choice, "AXValue")
        let selectedState = attr(choice, "AXSelected") as? Bool
        return parseInputChoiceSelection(
            role: role,
            valueNumber: valueNumber,
            valueString: valueString,
            selected: selectedState
        )
    }

    private func taskInputCardSnapshot(_ card: TaskInputCard) -> TaskInputCardSnapshot {
        let choices = card.choices.map { choice in
            TaskInputChoiceSnapshot(
                text: choice.text,
                enabled: (attr(choice.button, "AXEnabled") as? Bool) == true,
                selected: inputChoiceSelected(choice.button)
            )
        }
        let submitEnabled = card.submit.map { (attr($0, "AXEnabled") as? Bool) == true } ?? false
        let nextEnabled = card.nextButton.map { (attr($0, "AXEnabled") as? Bool) == true } ?? false
        return TaskInputCardSnapshot(
            question: card.question,
            choices: choices,
            multiSelect: card.multiSelect,
            submitEnabled: submitEnabled,
            nextEnabled: nextEnabled
        )
    }

    func answerTaskInput() throws -> [String: Any] {
        let changed = BridgeError("task_input_changed", "The original Gemini question could not be verified.")
        let rawAnswers = request.inputChoices ?? (request.inputChoice.map { [$0] } ?? [])
        var answers: [String] = []
        for item in rawAnswers where !answers.contains(item) { answers.append(item) }
        guard let id = request.nativeConversationID, let question = request.inputQuestion, !question.isEmpty,
              let options = request.inputOptions, !answers.isEmpty, let main = mainWindow() else {
            throw changed
        }
        try selectTaskForTracking(id, in: main)
        func verifiedCard() throws -> TaskInputCard {
            guard let selected = selectedConversation(main), label(selected, "AXIdentifier") == id,
                  let card = try taskInputCard(in: main), card.question == question, card.options == options,
                  isSelected(id, in: main, target: selected) else { throw changed }
            return card
        }
        func refreshedVerifiedCard() throws -> TaskInputCard {
            var refreshError: Error?
            let card: TaskInputCard? = try waitFor("ui_deadline", "Gemini's question card was temporarily unavailable while updating selections.", seconds: 1.5) { () -> TaskInputCard?? in
                do {
                    try self.yieldToSubmission()
                } catch {
                    refreshError = error
                    return .some(nil)
                }
                guard let selected = self.selectedConversation(main),
                      label(selected, "AXIdentifier") == id,
                      self.isSelected(id, in: main, target: selected) else { return nil }
                let status = SidebarTaskStatus(description: label(selected, "AXDescription"))
                if status == .running || status.hasResult {
                    refreshError = changed
                    return .some(nil)
                }
                let currentCard: TaskInputCard?
                do {
                    currentCard = try self.taskInputCard(in: main)
                } catch {
                    refreshError = error
                    return .some(nil)
                }
                guard let currentCard = currentCard else { return nil }
                if currentCard.question != question || currentCard.options != options {
                    refreshError = changed
                    return .some(nil)
                }
                return .some(currentCard)
            }
            if let refreshError = refreshError { throw refreshError }
            guard let card = card else { throw changed }
            return card
        }
        func confirmTaskInputTransition(seconds: TimeInterval = 5) throws {
            var consecutiveMissingCard = 0
            var yieldError: Error?
            let _: Bool = try waitFor("ui_deadline", "Gemini did not advance or submit the question.", seconds: seconds) { () -> Bool? in
                do {
                    try self.yieldToSubmission()
                } catch {
                    yieldError = error
                    return true
                }
                guard let current = self.selectedConversation(main),
                      self.isSelected(id, in: main, target: current) else { return nil }
                let status = SidebarTaskStatus(description: label(current, "AXDescription"))
                let currentCard: TaskInputCard?
                do {
                    currentCard = try self.taskInputCard(in: main)
                } catch {
                    yieldError = error
                    return true
                }
                let snapshot: TaskInputCardSnapshot?
                if let currentCard = currentCard {
                    consecutiveMissingCard = 0
                    snapshot = self.taskInputCardSnapshot(currentCard)
                } else {
                    consecutiveMissingCard += 1
                    snapshot = nil
                }
                let ack = evaluateTaskInputCommitAck(
                    sidebarStatus: status,
                    currentCard: snapshot,
                    expectedQuestion: question,
                    expectedOptions: options,
                    consecutiveMissingCard: consecutiveMissingCard
                )
                return ack == .confirmed ? true : nil
            }
            if let yieldError = yieldError { throw yieldError }
        }
        let card = try verifiedCard()
        if answers.count == 1 && answers[0] == "__skip__" {
            guard let skipButton = card.skipButton,
                  (attr(skipButton, "AXEnabled") as? Bool) != false else { throw changed }
            try press(skipButton) {
                guard self.isSelected(id, in: main) else { throw changed }
                try self.yieldToSubmission()
            }
            try confirmTaskInputTransition()
            return ["status": "input_skipped"]
        }
        let isCustomTextAnswer = card.isTextMode
            || (answers.count == 1 && card.textField != nil && !card.choices.contains(where: { $0.text == answers[0] }))
        if isCustomTextAnswer, let field = card.textField {
            let text = answers[0]
            try checkInputOwner()
            if mayUseForeground { _ = AXUIElementSetAttributeValue(field, "AXFocused" as CFString, kCFBooleanTrue) }
            let setResult = AXUIElementSetAttributeValue(field, "AXValue" as CFString, text as CFTypeRef)
            guard setResult == .success else { throw changed }
            var consecutiveMissingCard = 0
            var yieldError: Error?
            let ack: TaskInputChoiceAck = try waitFor("ui_deadline", "Gemini did not enable confirmation after entering text.", seconds: 5) { () -> TaskInputChoiceAck? in
                do {
                    try self.yieldToSubmission()
                } catch {
                    yieldError = error
                    return .advancedOrSubmitted
                }
                guard let current = self.selectedConversation(main),
                      self.isSelected(id, in: main, target: current) else { return nil }
                let status = SidebarTaskStatus(description: label(current, "AXDescription"))
                let currentCard: TaskInputCard?
                do {
                    currentCard = try self.taskInputCard(in: main)
                } catch {
                    yieldError = error
                    return .advancedOrSubmitted
                }
                let snapshot: TaskInputCardSnapshot?
                if let currentCard = currentCard {
                    consecutiveMissingCard = 0
                    snapshot = self.taskInputCardSnapshot(currentCard)
                } else {
                    consecutiveMissingCard += 1
                    snapshot = nil
                }
                let state = evaluateTaskInputTextAck(
                    sidebarStatus: status,
                    currentCard: snapshot,
                    expectedQuestion: question,
                    expectedOptions: options,
                    consecutiveMissingCard: consecutiveMissingCard
                )
                return state == .waiting ? nil : state
            }
            if let yieldError = yieldError { throw yieldError }
            if ack == .advancedOrSubmitted { return ["status": "input_selected"] }
            let updated = try verifiedCard()
            let pressedSubmit: Bool
            let commitButton: AXUIElement
            if let submitButton = updated.submit, (attr(submitButton, "AXEnabled") as? Bool) == true {
                commitButton = submitButton
                pressedSubmit = true
            } else if let nextButton = updated.nextButton, (attr(nextButton, "AXEnabled") as? Bool) == true {
                commitButton = nextButton
                pressedSubmit = false
            } else {
                throw BridgeError("ui_deadline", "Gemini confirmation button is not enabled yet.")
            }
            try press(commitButton) {
                guard self.isSelected(id, in: main) else { throw changed }
                try self.yieldToSubmission()
            }
            try confirmTaskInputTransition()
            return ["status": pressedSubmit ? "input_submitted" : "input_selected"]
        }
        var targetChoices: [(text: String, button: AXUIElement)] = []
        for answer in answers {
            guard let choice = card.choices.first(where: { $0.text == answer }),
                  (attr(choice.button, "AXEnabled") as? Bool) == true else { throw changed }
            targetChoices.append(choice)
        }
        let tracksSelectionState = targetChoices.allSatisfy { inputChoiceSelected($0.button) != nil }
        var workingCard = card
        var pressedAny = false
        var pressedDeselects = Set<String>()
        var pressedSelects = Set<String>()
        while true {
            let plannedAction = nextTaskInputChoiceAction(
                card: taskInputCardSnapshot(workingCard),
                answers: answers,
                pressedDeselects: pressedDeselects,
                pressedSelects: pressedSelects
            )
            guard let plannedAction = plannedAction else { break }
            let activeAction: TaskInputChoiceAction
            if pressedAny {
                workingCard = try refreshedVerifiedCard()
                guard let refreshedAction = nextTaskInputChoiceAction(
                    card: taskInputCardSnapshot(workingCard),
                    answers: answers,
                    pressedDeselects: pressedDeselects,
                    pressedSelects: pressedSelects
                ) else { break }
                activeAction = refreshedAction
            } else {
                activeAction = plannedAction
            }
            switch activeAction {
            case .deselect(let text):
                guard let choice = workingCard.choices.first(where: { $0.text == text }),
                      (attr(choice.button, "AXEnabled") as? Bool) == true else { throw changed }
                try press(choice.button) {
                    guard self.isSelected(id, in: main) else { throw changed }
                    try self.yieldToSubmission()
                }
                pressedDeselects.insert(text)
                pressedAny = true
            case .select(let text):
                guard let choice = workingCard.choices.first(where: { $0.text == text }),
                      (attr(choice.button, "AXEnabled") as? Bool) == true else { throw changed }
                try press(choice.button) {
                    guard self.isSelected(id, in: main) else { throw changed }
                    try self.yieldToSubmission()
                }
                pressedSelects.insert(text)
                pressedAny = true
            }
        }
        var consecutiveMissingCard = 0
        var yieldError: Error?
        let ack: TaskInputChoiceAck = try waitFor("ui_deadline", "Gemini's question did not acknowledge the option or enable confirmation.",
                                                  seconds: 5) { () -> TaskInputChoiceAck? in
            do {
                try self.yieldToSubmission()
            } catch {
                yieldError = error
                return .advancedOrSubmitted
            }
            guard let current = self.selectedConversation(main),
                  self.isSelected(id, in: main, target: current) else { return nil }
            let status = SidebarTaskStatus(description: label(current, "AXDescription"))
            let currentCard: TaskInputCard?
            do {
                currentCard = try self.taskInputCard(in: main)
            } catch {
                yieldError = error
                return .advancedOrSubmitted
            }
            let snapshot: TaskInputCardSnapshot?
            if let currentCard = currentCard {
                consecutiveMissingCard = 0
                snapshot = self.taskInputCardSnapshot(currentCard)
            } else {
                consecutiveMissingCard += 1
                snapshot = nil
            }
            let state = evaluateTaskInputChoiceAck(
                sidebarStatus: status,
                currentCard: snapshot,
                expectedQuestion: question,
                expectedOptions: options,
                answers: answers,
                tracksSelectionState: tracksSelectionState,
                deselectedChoices: pressedDeselects,
                consecutiveMissingCard: consecutiveMissingCard
            )
            return state == .waiting ? nil : state
        }
        if let yieldError = yieldError { throw yieldError }
        if ack == .advancedOrSubmitted { return ["status": "input_selected"] }
        let updated = try verifiedCard()
        let updatedSnapshot = taskInputCardSnapshot(updated)
        guard taskInputSelectionMatches(
            card: updatedSnapshot,
            answers: answers,
            tracksSelectionState: tracksSelectionState,
            deselectedChoices: pressedDeselects
        ) else {
            throw BridgeError("ui_deadline", "Gemini selection state did not match the requested answers before confirmation.")
        }
        let pressedSubmit: Bool
        let commitButton: AXUIElement
        if let submitButton = updated.submit, (attr(submitButton, "AXEnabled") as? Bool) == true {
            commitButton = submitButton
            pressedSubmit = true
        } else if let nextButton = updated.nextButton, (attr(nextButton, "AXEnabled") as? Bool) == true {
            commitButton = nextButton
            pressedSubmit = false
        } else {
            throw BridgeError("ui_deadline", "Gemini confirmation button is not enabled yet.")
        }
        try press(commitButton) {
            guard self.isSelected(id, in: main) else { throw changed }
            try self.yieldToSubmission()
        }
        try confirmTaskInputTransition()
        return ["status": pressedSubmit ? "input_submitted" : "input_selected"]
    }

    func stop() throws -> [String: Any] {
        guard let id = request.nativeConversationID, !id.isEmpty else {
            throw BridgeError("conversation_not_selected", "Gemini could not identify the task to stop.")
        }
        if mayUseForeground { try activateGemini() }
        var main = try focusMainWindow()
        try selectTaskForTracking(id, in: main)
        main = mainWindow() ?? main
        guard isSelected(id, in: main) else {
            throw BridgeError("conversation_not_selected", "Gemini switched away from the task before it could be stopped.")
        }

        let before = pickerElements(in: main)
        try checkForSheet(before)
        guard let stop = button(before, ["stop_button"]) else {
            return ["status": "not_running", "conversation_id": id, "window_title": label(main)]
        }
        try press(stop, verifyEffect: true) {
            guard self.isSelected(id, in: main, allowTitleFallback: true) else {
                throw BridgeError("conversation_not_selected", "Gemini switched away from the task before it could be stopped.")
            }
        }
        let _: Bool = try waitFor("stop_not_confirmed", "Gemini did not acknowledge the stop request.", seconds: 5,
                                  { () -> Bool? in
            guard let current = self.mainWindow(), self.isSelected(id, in: current, allowTitleFallback: true) else {
                return nil
            }
            let visible = self.pickerElements(in: current)
            return button(visible, ["stop_button"]) == nil ? true : nil
        })

        main = mainWindow() ?? main
        let status = SidebarTaskStatus(description: selectedConversation(main).map { label($0, "AXDescription") } ?? "")
        if let observed = try boundObservation(
            promptText: normalizedPrompt(request.message ?? ""),
            priorMatches: request.priorMatches,
            marker: request.marker,
            sidebarStatus: status
        ) {
            return observed
        }
        if let marker = request.marker, let observed = observation(marker: marker) {
            return observed
        }
        return ["status": "stopped", "conversation_id": id, "window_title": label(main)]
    }

    func query() throws -> [String: Any] {
        queryStage = "query_start"
        try yieldToSubmission()
        guard let marker = request.marker else { throw BridgeError("invalid_request", "Missing task marker.") }
        if let conversationID = request.nativeConversationID {
            queryStage = "main_window"
            var main: AXUIElement
            if let immediate = mainWindow() {
                main = immediate
            } else {
                main = try waitFor("window_unavailable", "Gemini's main window is not accessible.", seconds: hostProfile.swiftBudgets.replyWindowUnavailableWaitS) {
                    self.cachedMainWindow = nil
                    return self.mainWindow()
                }
            }
            queryStage = "sidebar_task"
            var visible: AXUIElement?
            var alreadySelected = false
            if let selected = selectedConversation(main), label(selected, "AXIdentifier") == conversationID {
                visible = selected
                alreadySelected = true
            } else {
                let rowLimit = usesNativeLauncher ? hostProfile.swiftBudgets.replyRowLimit : (request.allowUnlabelledLookup == false ? 16 : hostProfile.swiftBudgets.replyRowLimit)
                visible = sidebarTask(conversationID, in: main, maxRows: rowLimit)
            }
            try yieldToSubmission()
            if visible == nil, request.allowUnlabelledLookup != false {
                queryStage = "select_task_missing"
                do {
                    try selectTaskForTracking(conversationID, in: main)
                    main = mainWindow() ?? main
                    if let selected = selectedConversation(main), label(selected, "AXIdentifier") == conversationID {
                        visible = selected
                        alreadySelected = true
                    }
                } catch let error as BridgeError where error.code == "conversation_not_found" || error.code == "conversation_deleted_or_missing" {
                    return ["status": error.code, "detail": error.detail]
                }
            }
            try yieldToSubmission()
            let status: SidebarTaskStatus
            var isCurrent: Bool
            if let task = visible {
                let taskID: String
                let taskDesc: String
                if let fields = batchAttrs(task, ["AXIdentifier", "AXDescription"]) {
                    taskID = fields[0] as? String ?? ""
                    taskDesc = fields[1] as? String ?? ""
                } else {
                    taskID = label(task, "AXIdentifier")
                    taskDesc = label(task, "AXDescription")
                }
                guard taskID == conversationID else {
                    return ["status": "sidebar_waiting", "phase": "sidebar_not_visible"]
                }
                status = SidebarTaskStatus(description: taskDesc)
                if status == .running, request.recoveryMarker == nil, request.verifyDelivery != true {
                    return ["status": "sidebar_waiting", "phase": "generating"]
                }
                isCurrent = alreadySelected || isSelected(conversationID, in: main)
                if status == .running, !isCurrent, request.allowUnlabelledLookup == false {
                    return ["status": "sidebar_waiting", "phase": "generating"]
                }
                if status == .attention && request.verifyDelivery != true {
                    let flagged = ["status": "attention_required", "phase": "sidebar_attention"]
                    if !isCurrent {
                        guard request.allowUnlabelledLookup != false else { return flagged }
                        queryStage = "select_attention"
                        try selectTaskForTracking(conversationID, in: main, knownTarget: task)
                    }
                    let card = try taskInputCard(in: main)
                    guard isSelected(conversationID, in: main, allowTitleFallback: true) else { return flagged }
                    isCurrent = true
                    if let card {
                        return taskInputPayload(card)
                    }
                }
                if !isCurrent {
                    guard status.hasResult || request.allowUnlabelledLookup != false else {
                        return ["status": "sidebar_waiting", "phase": "awaiting_sidebar_status"]
                    }
                    queryStage = "focus_and_select"
                    if (attr(main, "AXMinimized") as? Bool) == true {
                        let focused = try focusMainWindow()
                        try selectTaskForTracking(conversationID, in: focused, knownTarget: CFEqual(focused, main) ? task : nil)
                        main = focused
                    } else {
                        try selectTaskForTracking(conversationID, in: main, knownTarget: task)
                    }
                }
            } else if isSelected(conversationID, in: main, allowTitleFallback: true) {
                status = .unlabelled
                isCurrent = true
            } else {
                return ["status": "sidebar_waiting", "phase": "sidebar_not_visible"]
            }
            queryStage = "bound_obs"
            if let recoveryMarker = request.recoveryMarker {
                if var result = try boundObservation(promptText: "", priorMatches: nil, marker: recoveryMarker, sidebarStatus: status, assumeSelected: true),
                   isSelected(conversationID, in: main, allowTitleFallback: true) {
                    if ["running", "attention_required", "completed", "task_failed"].contains(result["status"] as? String ?? "") {
                        result["turn_observed"] = true
                    }
                    return result
                }
                return ["status": "running", "phase": "recovery_waiting", "window_title": label(main)]
            }
            let result: [String: Any]?
            if let prompt = request.message,
               request.priorMatches != nil || request.previousPromptID != nil || request.previousPromptText != nil ||
                request.previousReplyHash != nil {
                result = try boundObservation(promptText: normalizedPrompt(prompt), priorMatches: request.priorMatches, sidebarStatus: status, assumeSelected: true)
            } else if request.mode == "task" {
                result = try boundObservation(promptText: "", priorMatches: nil, marker: marker, sidebarStatus: status, assumeSelected: true) ?? observation(marker: marker)
            } else {
                result = observation(marker: marker)
            }
            try yieldToSubmission()
            if var result, let latest = mainWindow(), CFEqual(main, latest), isSelected(conversationID, in: latest, allowTitleFallback: true) {
                if ["running", "attention_required", "completed", "task_failed"].contains(result["status"] as? String ?? "") ||
                    result["phase"] as? String == "completed_reply_unavailable" {
                    result["turn_observed"] = true
                }
                return result
            }
            if status == .attention && request.verifyDelivery != true {
                return ["status": "attention_required", "phase": "sidebar_attention"]
            }
            return ["status": "conversation_not_found", "detail": "Gemini has not exposed the submitted turn in the bound conversation yet."]
        }
        if let observation = observation(marker: marker) { return observation }
        try yieldToSubmission()
        if try reopenConversation(marker: marker), let observation = observation(marker: marker) {
            return observation
        }
        try yieldToSubmission()
        return ["status": "conversation_not_found", "detail": "The task is not visible in Gemini. Open its original task conversation and query the same task ID."]
    }
}

func parseInputChoiceSelection(
    role: String,
    valueNumber: Int?,
    valueString: String,
    selected: Bool?
) -> Bool? {
    let valueState: Bool? = {
        if let num = valueNumber {
            if num == 1 { return true }
            if num == 0 { return false }
        }
        switch valueString.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "已选中", "选中", "selected", "1", "true": return true
        case "未选中", "not selected", "unselected", "0", "false": return false
        default: return nil
        }
    }()
    if role == "AXCheckBox" || role == "AXRadioButton" {
        return valueState ?? selected
    }
    if let selected = selected, selected { return true }
    if let valueState = valueState { return valueState }
    return selected
}

struct TaskInputChoiceSnapshot: Equatable {
    let text: String
    let enabled: Bool
    let selected: Bool?
}

struct TaskInputCardSnapshot: Equatable {
    let question: String
    let choices: [TaskInputChoiceSnapshot]
    let multiSelect: Bool
    let submitEnabled: Bool
    let nextEnabled: Bool

    var options: [String] { choices.map(\.text) }
}

enum TaskInputChoiceAction: Equatable {
    case deselect(String)
    case select(String)
}

enum TaskInputChoiceAck: Equatable {
    case waiting
    case advancedOrSubmitted
    case readyToSubmit
    case readyToAdvance
}

enum TaskInputCommitAck: Equatable {
    case waiting
    case confirmed
}

func nextTaskInputChoiceAction(
    card: TaskInputCardSnapshot,
    answers: [String],
    pressedDeselects: Set<String> = [],
    pressedSelects: Set<String> = []
) -> TaskInputChoiceAction? {
    let answerSet = Set(answers)
    if card.multiSelect {
        for choice in card.choices where !answerSet.contains(choice.text) {
            if choice.selected == true, !pressedDeselects.contains(choice.text) {
                return .deselect(choice.text)
            }
        }
    }
    for answer in answers {
        guard let choice = card.choices.first(where: { $0.text == answer }) else { continue }
        if choice.selected == true { continue }
        if !pressedSelects.contains(answer) {
            return .select(answer)
        }
    }
    return nil
}

func taskInputSelectionMatches(
    card: TaskInputCardSnapshot,
    answers: [String],
    tracksSelectionState: Bool,
    deselectedChoices: Set<String> = []
) -> Bool {
    let answerSet = Set(answers)
    if tracksSelectionState {
        let allTargetsSelected = answers.allSatisfy { answer in
            card.choices.first(where: { $0.text == answer })?.selected == true
        }
        guard allTargetsSelected else { return false }
    }
    if card.multiSelect {
        for choice in card.choices where !answerSet.contains(choice.text) {
            if choice.selected == true { return false }
            if deselectedChoices.contains(choice.text) && choice.selected != false {
                return false
            }
        }
    } else if tracksSelectionState {
        for choice in card.choices where !answerSet.contains(choice.text) {
            if choice.selected == true { return false }
        }
    }
    return true
}

func evaluateTaskInputChoiceAck(
    sidebarStatus: SidebarTaskStatus,
    currentCard: TaskInputCardSnapshot?,
    expectedQuestion: String,
    expectedOptions: [String],
    answers: [String],
    tracksSelectionState: Bool,
    deselectedChoices: Set<String> = [],
    consecutiveMissingCard: Int
) -> TaskInputChoiceAck {
    if sidebarStatus == .running || sidebarStatus.hasResult {
        return .advancedOrSubmitted
    }
    guard let currentCard = currentCard else {
        return consecutiveMissingCard >= 2 ? .advancedOrSubmitted : .waiting
    }
    if currentCard.question != expectedQuestion || currentCard.options != expectedOptions {
        return .advancedOrSubmitted
    }
    guard taskInputSelectionMatches(
        card: currentCard,
        answers: answers,
        tracksSelectionState: tracksSelectionState,
        deselectedChoices: deselectedChoices
    ) else {
        return .waiting
    }
    if currentCard.submitEnabled {
        return .readyToSubmit
    }
    if currentCard.nextEnabled {
        return .readyToAdvance
    }
    return .waiting
}

func evaluateTaskInputTextAck(
    sidebarStatus: SidebarTaskStatus,
    currentCard: TaskInputCardSnapshot?,
    expectedQuestion: String,
    expectedOptions: [String],
    consecutiveMissingCard: Int
) -> TaskInputChoiceAck {
    if sidebarStatus == .running || sidebarStatus.hasResult {
        return .advancedOrSubmitted
    }
    guard let currentCard = currentCard else {
        return consecutiveMissingCard >= 2 ? .advancedOrSubmitted : .waiting
    }
    if currentCard.question != expectedQuestion || currentCard.options != expectedOptions {
        return .advancedOrSubmitted
    }
    if currentCard.submitEnabled {
        return .readyToSubmit
    }
    if currentCard.nextEnabled {
        return .readyToAdvance
    }
    return .waiting
}

func evaluateTaskInputCommitAck(
    sidebarStatus: SidebarTaskStatus,
    currentCard: TaskInputCardSnapshot?,
    expectedQuestion: String,
    expectedOptions: [String],
    consecutiveMissingCard: Int
) -> TaskInputCommitAck {
    if sidebarStatus == .running || sidebarStatus.hasResult {
        return .confirmed
    }
    guard let currentCard = currentCard else {
        return consecutiveMissingCard >= 2 ? .confirmed : .waiting
    }
    if currentCard.question != expectedQuestion || currentCard.options != expectedOptions {
        return .confirmed
    }
    return .waiting
}
