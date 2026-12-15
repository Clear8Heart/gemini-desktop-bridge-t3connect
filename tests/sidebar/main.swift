let cases: [(String, SidebarTaskStatus)] = [
    ("“Gemini 原生任务测试”，进行中", .running),
    ("“Gemini 原生任务测试”，准备就绪", .ready),
    ("“任务标题里包含‘准备就绪’”，需要注意", .attention),
    ("“任务标题有引号 ”，已完成”，进行中", .running),
    ("\"Sample\", Failed", .failed),
    ("标题里有进行中或需要注意", .unlabelled),
    ("“某任务”，未知状态", .unlabelled),
]

for (description, expected) in cases {
    precondition(SidebarTaskStatus(description: description) == expected, description)
}

var observed: [Int] = []
func resolveLiveRow(_ row: Int) -> String? {
    observed.append(row)
    return row == 2 && observed.filter { $0 == row }.count == 1 ? "task" : nil
}
precondition(firstResolved([1, 2, 3], resolveLiveRow) == "task")
precondition(observed == [1, 2])

precondition(conversationSearchRowID(for: "sidebar.conversation.c_123") == "gemini_search_row_c_123")
precondition(conversationSearchRowID(for: "sidebar.conversation.") == nil)
precondition(conversationSearchRowID(for: "Gemini task title") == nil)
precondition(isConversationSearchCandidate("gemini_search_row_another", expectedID: "gemini_search_row_native",
                                           title: "Gemini 原生任务测试", labels: ["Gemini 原生任务测试，12 月 3 日"]))
precondition(!isConversationSearchCandidate("unrelated_button", expectedID: "gemini_search_row_native",
                                            title: "Gemini 原生任务测试", labels: ["Gemini 原生任务测试"]))
precondition(canDismissBridgeSearch(newWindow: true, currentText: "", ownedText: "", userInteracted: false))
precondition(canDismissBridgeSearch(newWindow: true, currentText: "Demo", ownedText: "Demo", userInteracted: false))
precondition(!canDismissBridgeSearch(newWindow: false, currentText: "", ownedText: "", userInteracted: false))
precondition(!canDismissBridgeSearch(newWindow: true, currentText: nil, ownedText: "", userInteracted: false))
precondition(!canDismissBridgeSearch(newWindow: true, currentText: "edited", ownedText: "Demo", userInteracted: false))
precondition(!canDismissBridgeSearch(newWindow: true, currentText: "", ownedText: "", userInteracted: true))

let candidate = "sidebar.conversation.c_new"
let previous = "sidebar.conversation.c_old"
precondition(verifiedFirstConversation(candidate, previousID: previous, markerVisible: { true }, selectedID: { candidate }) == candidate)
precondition(verifiedFirstConversation(previous, previousID: previous, markerVisible: { fatalError() }, selectedID: { previous }) == nil)
precondition(verifiedFirstConversation(candidate, previousID: nil, markerVisible: { false }, selectedID: { fatalError() }) == nil)
precondition(verifiedFirstConversation(candidate, previousID: nil, markerVisible: { true }, selectedID: { previous }) == nil)
precondition(verifiedFirstConversation(candidate, previousID: nil, markerVisible: { true }, selectedID: { nil }) == nil)
precondition(verifiedFirstConversation("sidebar.conversation.", previousID: nil, markerVisible: { fatalError() }, selectedID: { nil }) == nil)

precondition(isNativeQuestionAnswerSummary("回答了 1 个问题\n\n输出示例要哪种形式？\n只保留字段说明"))
precondition(isNativeQuestionAnswerSummary("Answered 2 questions\n\nWhich format?\nXML\nInclude examples?\nNo"))
precondition(!isNativeQuestionAnswerSummary("回答了 1 个问题"))
precondition(!isNativeQuestionAnswerSummary("请修改回答了 1 个问题\n\n输出格式\nXML"))
precondition(!isNativeQuestionAnswerSummary("请继续\n\n输出格式\nXML"))

// Bound window-title fallback matching (for virtualized/scrolled-off or collapsed sidebar)
precondition(matchesBoundWindowTitle(
    expectedID: "sidebar.conversation.c_4088f92b0dcc824e",
    requestConversationID: "sidebar.conversation.c_4088f92b0dcc824e",
    requestConversationTitle: "论文选题与实证方案优化",
    requestWindowTitle: nil,
    actualWindowTitle: "Gemini - 论文选题与实证方案优化"
))
precondition(matchesBoundWindowTitle(
    expectedID: "sidebar.conversation.c_4088f92b0dcc824e",
    requestConversationID: "c_4088f92b0dcc824e",
    requestConversationTitle: nil,
    requestWindowTitle: "Gemini — 论文选题与实证方案优化",
    actualWindowTitle: "Gemini - 论文选题与实证方案优化"
))
precondition(!matchesBoundWindowTitle(
    expectedID: "sidebar.conversation.c_4088f92b0dcc824e",
    requestConversationID: "sidebar.conversation.c_other",
    requestConversationTitle: "论文选题与实证方案优化",
    requestWindowTitle: nil,
    actualWindowTitle: "Gemini - 论文选题与实证方案优化"
))
precondition(!matchesBoundWindowTitle(
    expectedID: "sidebar.conversation.c_4088f92b0dcc824e",
    requestConversationID: "sidebar.conversation.c_4088f92b0dcc824e",
    requestConversationTitle: "论文选题与实证方案优化",
    requestWindowTitle: nil,
    actualWindowTitle: "Gemini"
))
precondition(!matchesBoundWindowTitle(
    expectedID: "sidebar.conversation.c_4088f92b0dcc824e",
    requestConversationID: "sidebar.conversation.c_4088f92b0dcc824e",
    requestConversationTitle: "新对话",
    requestWindowTitle: nil,
    actualWindowTitle: "Gemini - 新对话"
))
precondition(!matchesBoundWindowTitle(
    expectedID: "sidebar.conversation.c_4088f92b0dcc824e",
    requestConversationID: "sidebar.conversation.c_4088f92b0dcc824e",
    requestConversationTitle: "",
    requestWindowTitle: nil,
    actualWindowTitle: "Gemini - 论文选题与实证方案优化"
))

// Deep-link URL formatting and transport selection
precondition(conversationDeepLinkHexID(from: "sidebar.conversation.c_4088f92b0dcc824e") == "4088f92b0dcc824e")
precondition(conversationDeepLinkHexID(from: "c_4088f92b0dcc824e") == "4088f92b0dcc824e")
precondition(conversationDeepLinkHexID(from: "4088f92b0dcc824e") == "4088f92b0dcc824e")
precondition(conversationDeepLinkHexID(from: "sidebar.conversation.") == nil)
precondition(conversationDeepLinkHexID(from: "c_") == nil)
precondition(conversationDeepLinkHexID(from: "bad/path") == nil)
precondition(conversationDeepLinkURL(for: "sidebar.conversation.c_4088f92b0dcc824e")?.absoluteString == "googlegemini://conversation/4088f92b0dcc824e")
precondition(conversationDeepLinkURL(for: "") == nil)
precondition(preferredDeepLinkTransport(usesNativeLauncher: false, hasApplicationURL: true) == .workspaceWithAppleEventFallback)
precondition(preferredDeepLinkTransport(usesNativeLauncher: false, hasApplicationURL: false) == .appleEventOnly)
precondition(preferredDeepLinkTransport(usesNativeLauncher: true, hasApplicationURL: true) == .appleEventOnly)
precondition(preferredDeepLinkTransport(usesNativeLauncher: true, hasApplicationURL: false) == .appleEventOnly)

// In-place ChatStore WAL submit delivery confirmation helper
precondition(BridgeDaemon.canConfirmSubmitViaChatStore(
    baselineUserTurns: 3, baselineAssistantTurns: 3,
    currentUserTurns: 4, currentAssistantTurns: 3,
    sidebarStatus: .running
))
precondition(BridgeDaemon.canConfirmSubmitViaChatStore(
    baselineUserTurns: 3, baselineAssistantTurns: 3,
    currentUserTurns: 4, currentAssistantTurns: 3,
    sidebarStatus: nil
))
precondition(!BridgeDaemon.canConfirmSubmitViaChatStore(
    baselineUserTurns: 3, baselineAssistantTurns: 3,
    currentUserTurns: 3, currentAssistantTurns: 3,
    sidebarStatus: .running
))
precondition(!BridgeDaemon.canConfirmSubmitViaChatStore(
    baselineUserTurns: 3, baselineAssistantTurns: 3,
    currentUserTurns: 4, currentAssistantTurns: 4,
    sidebarStatus: .running
))
precondition(!BridgeDaemon.canConfirmSubmitViaChatStore(
    baselineUserTurns: 3, baselineAssistantTurns: 3,
    currentUserTurns: 4, currentAssistantTurns: 3,
    sidebarStatus: .ready
))
precondition(!BridgeDaemon.canConfirmSubmitViaChatStore(
    baselineUserTurns: 3, baselineAssistantTurns: 3,
    currentUserTurns: 4, currentAssistantTurns: 3,
    sidebarStatus: .attention
))
precondition(!BridgeDaemon.canConfirmSubmitViaChatStore(
    baselineUserTurns: 3, baselineAssistantTurns: 3,
    currentUserTurns: 4, currentAssistantTurns: 3,
    sidebarStatus: .failed
))

// BridgeDaemon binary identity change detection (stale binary after rebuild)
let idA = BridgeDaemon.BinaryIdentity(inode: 1001, size: 500_000, mtimeSec: 1_700_000_000, mtimeNsec: 0)
let idB = BridgeDaemon.BinaryIdentity(inode: 1002, size: 500_000, mtimeSec: 1_700_000_000, mtimeNsec: 0)
let idC = BridgeDaemon.BinaryIdentity(inode: 1001, size: 500_000, mtimeSec: 1_700_000_010, mtimeNsec: 0)
precondition(!BridgeDaemon.binaryIdentityChanged(initial: idA, current: idA))
precondition(BridgeDaemon.binaryIdentityChanged(initial: idA, current: idB))
precondition(BridgeDaemon.binaryIdentityChanged(initial: idA, current: idC))
precondition(!BridgeDaemon.binaryIdentityChanged(initial: nil, current: idA))
precondition(!BridgeDaemon.binaryIdentityChanged(initial: idA, current: nil))

print("Sidebar status and question summary parsing passed")
