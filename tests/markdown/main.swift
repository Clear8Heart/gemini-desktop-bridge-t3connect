let wrapper = "## 标题\nThis **strong** and *italic* inline code Example.\n * Apple\n| Item | Count |\n|---|---|\n| Pear | 22 |\n```python\nprint(42)\n```\nEnd"
let axPlain = "标题\nThis strong and italic inline code Example.\n\u{fffc}Apple\nItem\nCount\nPear\n22\n\u{fffc}\nEnd"
precondition(AXMarkdown.matched(wrapper, plain: axPlain, hasCode: true) == wrapper)
precondition(AXMarkdown.matched(wrapper, plain: axPlain + " missing tail", hasCode: true) == nil)
precondition(AXMarkdown.matched("**other**", plain: "short", hasCode: false) == nil)
precondition(AXMarkdown.matched("```swift\nlet n = 1\n```", plain: "\u{fffc}", hasCode: true) != nil)
precondition(AXMarkdown.matched("activity text", plain: "", hasCode: false) == nil)
let inline = NSMutableAttributedString(string: "inline code Example")
inline.addAttribute(.link, value: "https://example.org/", range: NSRange(location: 12, length: 7))
inline.addAttribute(.font, value: NSFont.monospacedSystemFont(ofSize: 17, weight: .regular), range: NSRange(location: 0, length: 11))
precondition(AXMarkdown.enrich(wrapper, attributed: inline).contains("`inline code` [Example](<https://example.org/>)"))
precondition(AXMarkdown.enrich("`inline code` Example Example", attributed: inline) == "`inline code` Example Example")
let copiedHTML = """
<h2>活动设计</h2>
<p><strong>优先验证</strong> <code>goal_steps</code>，再看 <a href="https://example.org/docs">文档</a>。</p>
<ol start="3"><li><p>先检查</p><ul><li>子步骤</li></ul></li><li>再发布</li></ol>
<table><thead><tr><th>项目</th><th>结果</th></tr></thead><tbody><tr><td>A | B</td><td>通过</td></tr></tbody></table>
<pre><code class="language-swift">let value = 1
  print(value)
</code></pre>
"""
let copiedMarkdown = MarkdownReply.fromHTML(copiedHTML)?.markdown ?? ""
precondition(copiedMarkdown.contains("## 活动设计"))
precondition(copiedMarkdown.contains("**优先验证** `goal_steps`，再看 [文档](<https://example.org/docs>)。"))
precondition(copiedMarkdown.contains("3. 先检查\n   - 子步骤\n4. 再发布"))
precondition(copiedMarkdown.contains("| 项目 | 结果 |\n| --- | --- |\n| A \\| B | 通过 |"))
precondition(copiedMarkdown.contains("```swift\nlet value = 1\n  print(value)\n```"))
let mixedReply = MarkdownReply.fromHTML("""
<p>Reply with an image</p>
<a href="https://lh3.googleusercontent.com/gg/link">Linked file</a>
<img src="https://lh3.googleusercontent.com/a/avatar" alt="Avatar">
<img src="https://lh3.googleusercontent.com/gg/current" alt="Current image">
""")
precondition(mixedReply?.mediaURLs == ["https://lh3.googleusercontent.com/gg/current"])
let imageOnlyReply = MarkdownReply.fromHTML("<img src='https://lh3.googleusercontent.com/gg-dl/current'>")
precondition(imageOnlyReply?.markdown == nil)
precondition(imageOnlyReply?.mediaURLs == ["https://lh3.googleusercontent.com/gg-dl/current"])
precondition(MarkdownReply.cleanAX("前\u{FFFC}文\u{2060} `value`") == "前文 `value`")
precondition(isGeminiFailurePlaceholder("出了点问题。 \n请稍后重试。"))
precondition(isGeminiFailurePlaceholder("Something went wrong. Please try again later."))
precondition(!isGeminiFailurePlaceholder("日志显示：出了点问题。请稍后重试。"))

let tree = [
    "row": ["cell"],
    "cell": ["message"],
    "message": ["activity-toggle", "activity-group", "reply-text", "reply-code", "footer"],
    "activity-group": ["要运行“Start Process”吗？ · 允许", "Checking your workspace status for untracked files", "完成"],
    "footer": ["feedback", "copy-button"],
]
func descendants(_ name: String) -> [String] {
    [name] + (tree[name] ?? []).flatMap(descendants)
}
let taskBody = ReplyBody.taskNodes(descendants("row"), copy: "copy-button",
                                  children: { tree[$0] ?? [] }, matches: ==)
precondition(taskBody == ["activity-toggle", "activity-group", "reply-text", "reply-code"],
             "Task reply must exclude activity descendants and keep the body and code")

let deepTree = [
    "row": ["wrapper"],
    "wrapper": ["cell"],
    "cell": ["section"],
    "section": ["message"],
    "message": ["activity-toggle", "activity-group", "deep-text", "deep-code", "footer"],
    "activity-group": ["要运行“Start Process”吗？ · 允许", "Nested step"],
    "footer": ["thumb-up", "thumb-down", "deep-copy"],
]
func deepDescendants(_ name: String) -> [String] {
    [name] + (deepTree[name] ?? []).flatMap(deepDescendants)
}
let deepBody = ReplyBody.taskNodes(deepDescendants("row"), copy: "deep-copy",
                                   children: { deepTree[$0] ?? [] }, matches: ==)
precondition(deepBody == ["activity-toggle", "activity-group", "deep-text", "deep-code"],
             "Deeply nested task reply must walk upward and exclude activity descendants")

precondition(!ReplyBody.needsClipboardMarkdown(roles: ["AXStaticText"], identifiers: [], rawText: "Simple plain reply"))
precondition(ReplyBody.needsClipboardMarkdown(roles: ["AXStaticText"], identifiers: [], rawText: ""))
precondition(ReplyBody.needsClipboardMarkdown(roles: ["AXStaticText"], identifiers: [], rawText: "Has attachment \u{FFFC}"))
precondition(ReplyBody.needsClipboardMarkdown(roles: ["AXLink"], identifiers: [], rawText: "See docs"))
precondition(ReplyBody.needsClipboardMarkdown(roles: ["AXTable"], identifiers: [], rawText: "Col1 Col2"))
precondition(ReplyBody.needsClipboardMarkdown(roles: ["AXStaticText"], identifiers: ["code-widget-1"], rawText: "let x = 1"))

precondition(isGeminiStoppedResponseMarker("你已让系统停止回答"))
precondition(isGeminiStoppedResponseMarker("你已让系统停止回答。"))
precondition(isGeminiStoppedResponseMarker("You stopped this response"))
precondition(isGeminiStoppedResponseMarker("You stopped this response."))
precondition(!isGeminiStoppedResponseMarker("日志显示：你已让系统停止回答"))
precondition(!isGeminiStoppedResponseMarker("Note: You stopped this response earlier"))

let stoppedTree = [
    "row": ["cell"],
    "cell": ["message"],
    "message": ["activity-toggle", "copy-button-copy-button", "stopped-notice", "legal-group"],
    "legal-group": ["report-legal-issue"],
]
func stoppedDescendants(_ name: String) -> [String] {
    [name] + (stoppedTree[name] ?? []).flatMap(stoppedDescendants)
}
let stoppedByMarker = ReplyBody.taskNodes(stoppedDescendants("row"), copy: "stopped-notice",
                                          children: { stoppedTree[$0] ?? [] }, matches: ==)
precondition(stoppedByMarker == ["activity-toggle", "copy-button-copy-button"],
             "Stopped response sliced at notice must keep body and exclude notice and legal footer")
let stoppedByLegal = ReplyBody.taskNodes(stoppedDescendants("row"), copy: "report-legal-issue",
                                         children: { stoppedTree[$0] ?? [] }, matches: ==)
precondition(stoppedByLegal == ["activity-toggle", "copy-button-copy-button", "stopped-notice"],
             "Stopped response sliced at report-legal-issue must keep body before legal group")

func runUnanchored(_ headings: [(Int, Bool)], priorMatches: Int, recoverUniquePrompt: Bool = false,
                   requireTrailing: Bool = false) -> Int? {
    var matcher = UnanchoredPromptMatcher(priorMatches: priorMatches, recoverUniquePrompt: recoverUniquePrompt,
                                        requireTrailing: requireTrailing)
    for (index, matches) in headings {
        guard matcher.observe(index: index, matchesPrompt: matches) else { return nil }
    }
    return matcher.promptIndex
}

precondition(runUnanchored([(24, true), (34, true), (66, true)], priorMatches: 0) == 66,
             "Virtualized priorMatches=0 must pick the latest matching prompt rather than latching onto an ancient row")
precondition(runUnanchored([(24, true), (60, false), (66, true), (70, false)], priorMatches: 0) == 66,
             "Unanchored matcher must keep the latest matching prompt even when a different prompt follows")
precondition(runUnanchored([(24, true)], priorMatches: 1) == nil,
             "Unanchored matcher must wait while visible match count does not exceed priorMatches")
precondition(runUnanchored([(24, true), (66, true)], priorMatches: 1) == 66,
             "Unanchored matcher must select the new match once visible count exceeds priorMatches")
precondition(runUnanchored([(10, false), (24, true)], priorMatches: 0, recoverUniquePrompt: true) == 24,
             "Unique prompt recovery must accept a single trailing match")
precondition(runUnanchored([(24, true), (66, true)], priorMatches: 0, recoverUniquePrompt: true) == nil,
             "Unique prompt recovery must reject duplicate matches")
precondition(runUnanchored([(24, true), (30, false)], priorMatches: 0, recoverUniquePrompt: true) == nil,
             "Unique prompt recovery must reject non-trailing matches")

precondition(isGeminiWaitingForInputStatus("正在等待输入"))
precondition(isGeminiWaitingForInputStatus("正在等待输入..."))
precondition(isGeminiWaitingForInputStatus("等待输入。"))
precondition(isGeminiWaitingForInputStatus("Waiting for input"))
precondition(isGeminiWaitingForInputStatus("Waiting for your input."))
precondition(!isGeminiWaitingForInputStatus("当前服务已重启，不再处于正在等待输入状态"))
precondition(!isGeminiWaitingForInputStatus("The server is waiting for input from client"))

precondition(isGeminiThinkingStatus("正在深入思考"))
precondition(isGeminiThinkingStatus("Thinking..."))
precondition(!isGeminiThinkingStatus("我刚才正在深入思考你的架构方案"))
precondition(isGeminiTransientStatusText("正在深入思考"))
precondition(isGeminiTransientStatusText("正在等待输入"))
precondition(isGeminiTransientStatusText("你已让系统停止回答"))
precondition(!isGeminiTransientStatusText("服务已重启并返回 200 OK"))

precondition(matchesBoundPromptText("重启 http://127.0.0.1:3042/studio?section=goals&tab=current 这个",
                                    prompt: "重启http://127.0.0.1:3042/studio?section=goals&tab=current 这个"))
precondition(matchesBoundPromptText("前\u{FFFC}置提示", prompt: "前置提示"))
precondition(!matchesBoundPromptText("另一条命令", prompt: "重启http://127.0.0.1:3042/studio?section=goals&tab=current 这个"))

precondition(runUnanchored([(24, true), (60, false)], priorMatches: 0, requireTrailing: true) == nil,
             "Unobserved priorMatches=0 must reject non-trailing historical prompt matches")
precondition(runUnanchored([(24, true), (60, false), (66, true)], priorMatches: 0, requireTrailing: true) == 66,
             "Unobserved priorMatches=0 must accept the new trailing prompt match")
precondition(runUnanchored([(66, true), (70, false)], priorMatches: 0, requireTrailing: false) == 66,
             "Observed match must remain pinned even if a subsequent prompt follows")

func rowSignal(failure: Bool = false, waiting: Bool = false, thinking: Bool = false, copy: Bool = false,
               stopped: Bool = false, readable: Bool = false, artifact: Bool = false) -> TurnRowSignal {
    TurnRowSignal(hasFailure: failure, isWaitingForInput: waiting, isThinking: thinking, hasCopyButton: copy,
                  hasExplicitStoppedMarker: stopped, hasReadableReply: readable, hasArtifactPreview: artifact)
}

let c1 = TurnStateClassifier.classify(
    rows: [rowSignal(waiting: true)], sidebarStatus: .attention, toolbarDone: true,
    allowScrollReveal: false, hasInitialError: false
)
precondition(c1.outcome == .waitingForInput && !c1.done,
             "Waiting confirmation row with stale toolbarDone must stay waitingForInput")

let c2 = TurnStateClassifier.classify(
    rows: [rowSignal(thinking: true)], sidebarStatus: .unlabelled, toolbarDone: true,
    allowScrollReveal: false, hasInitialError: false
)
precondition(c2.outcome == .thinking,
             "Thinking row must stay running instead of latching onto stale toolbarDone")

let c3 = TurnStateClassifier.classify(
    rows: [rowSignal(stopped: true, readable: true)], sidebarStatus: .ready, toolbarDone: false,
    allowScrollReveal: false, hasInitialError: false
)
precondition(c3.outcome == .completed(rowIndex: 0, viaCopyButton: false))

let c4 = TurnStateClassifier.classify(
    rows: [rowSignal(stopped: true, readable: false)], sidebarStatus: .failed, toolbarDone: false,
    allowScrollReveal: false, hasInitialError: false
)
precondition(c4.outcome == .stoppedEmpty)

let c5 = TurnStateClassifier.classify(
    rows: [rowSignal(copy: true, readable: true)], sidebarStatus: .ready, toolbarDone: true,
    allowScrollReveal: false, hasInitialError: false
)
precondition(c5.outcome == .completed(rowIndex: 0, viaCopyButton: true))

let c6 = TurnStateClassifier.classify(
    rows: [rowSignal(copy: true, readable: true), rowSignal(waiting: true)],
    sidebarStatus: .running, toolbarDone: true, allowScrollReveal: false, hasInitialError: false
)
precondition(c6.outcome == .waitingForInput,
             "Later waiting-for-input confirmation row must supersede earlier sub-step copy-button")

let c7 = TurnStateClassifier.classify(
    rows: [rowSignal(waiting: true), rowSignal(copy: true, readable: true)],
    sidebarStatus: .ready, toolbarDone: true, allowScrollReveal: false, hasInitialError: false
)
precondition(c7.outcome == .completed(rowIndex: 1, viaCopyButton: true))

let c8 = TurnStateClassifier.classify(
    rows: [], sidebarStatus: .attention, toolbarDone: true, allowScrollReveal: false, hasInitialError: false
)
precondition(c8.outcome == .sidebarAttention && !c8.done)

precondition(isBlankComposerText(""))
precondition(isBlankComposerText(" "))
precondition(isBlankComposerText(" \n\t\u{200B}\u{2060}\u{FEFF} "))
precondition(isBlankComposerText("\u{FFFC}"), "Object replacement placeholder must count as blank draft")
precondition(!isBlankComposerText(" a "))

let fullPlain = "已全部完成既定验证：\n"
    + String(repeating: "1. 回归测试通过 tests/test_app_production_wiring.py\n", count: 25)
    + "### 3. 重启并验证 8770 工作台服务\n已停止旧进程 PID 51591，重新拉起新进程 PID 85866，健康检查返回 HTTP 200。"
let truncatedAXDesc = "已全部完成既定验证：\n"
    + String(repeating: "1. 回归测试通过 tests/test_app_production_wiring.py\n", count: 25)
    + "### 3. 重启并验证 8770 工作台服务\n * 已停止"
precondition(MarkdownReply.isTruncatedMarkdown(truncatedAXDesc, comparedTo: fullPlain),
             "Truncated AXDescription missing tail must be detected")
precondition(MarkdownReply.preferCompleteMarkdown(truncatedAXDesc, plain: fullPlain) == nil,
             "preferCompleteMarkdown must reject truncated markdown")
let completeMd = "**已全部完成既定验证**：\n"
    + String(repeating: "- 回归测试通过 `tests/test_app_production_wiring.py`\n", count: 25)
    + "### 3. 重启并验证 `8770` 工作台服务\n- 已停止旧进程 PID `51591`，重新拉起新进程 PID `85866`，健康检查返回 `HTTP 200`。"
precondition(!MarkdownReply.isTruncatedMarkdown(completeMd, comparedTo: fullPlain),
             "Complete formatted markdown must not be flagged as truncated")
precondition(MarkdownReply.preferCompleteMarkdown(completeMd, plain: fullPlain) == completeMd,
             "preferCompleteMarkdown must preserve complete formatted markdown")
