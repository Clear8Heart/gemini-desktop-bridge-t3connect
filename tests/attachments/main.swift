let uploaded = "771f9ae7.png"
precondition(isAttachmentPreview(["", "预览附件"]))
precondition(isAttachmentPreview(["Preview Attachment"]))
precondition(!isAttachmentPreview(["移除附件", "重试上传"]))
precondition(!isAttachmentPreview(["Preview Attachment: old.png"]))

let pickerTree: [Int: (String, String?, [Int])] = [
    0: ("AXWindow", nil, [1, 2, 3, 4]),
    1: ("AXGroup", nil, [5]),
    2: ("AXList", nil, [6]),
    3: ("AXList", nil, [7, 8]),
    4: ("AXList", nil, []),
    5: ("AXTextField", uploaded, []),
    6: ("AXGroup", nil, [9]),
    7: ("AXGroup", nil, [10]),
    8: ("AXGroup", nil, []),
    9: ("AXTextField", "other.png", []),
    10: ("AXGroup", nil, [11]),
    11: ("AXTextField", uploaded, []),
]
let outlineTree: [Int: (String, String?, [Int])] = [
    0: ("AXWindow", nil, [1, 4]),
    1: ("AXOutline", nil, [2]), 2: ("AXRow", nil, [3]), 3: ("AXTextField", uploaded, []),
    4: ("AXFileList", nil, [5]), 5: ("AXRow", nil, [6]), 6: ("AXCell", nil, [7]),
    7: ("AXTextField", uploaded, [])
]
let outlineMatch = attachmentRow(in: 0, named: uploaded, continuing: { true }, read: { outlineTree[$0] })
precondition(outlineMatch?.list == 4 && outlineMatch?.row == 5)
precondition(attachmentRow(in: 1, named: uploaded, continuing: { true }, read: { outlineTree[$0] }) == nil)
var inspected: [Int] = []
let match = attachmentRow(in: 0, named: uploaded, continuing: { true }) { element in
    inspected.append(element)
    return pickerTree[element]
}
precondition(match?.list == 3 && match?.row == 7)
precondition(Set(inspected).count == inspected.count && !inspected.contains(8) && !inspected.contains(4))
precondition(attachmentRow(in: 0, named: uploaded, continuing: { false }, read: { _ in fatalError() }) == nil)
precondition(attachmentRow(in: 0, named: "missing.png", continuing: { true }, read: { pickerTree[$0] }) == nil)

precondition(isAttachmentUploadRetry(
    role: "AXButton", description: "重新尝试上传", help: uploaded, target: uploaded
))
precondition(isAttachmentUploadRetry(
    role: "AXButton", description: "Retry upload", help: uploaded, target: uploaded
))
precondition(isAttachmentUploadRetry(
    role: "AXButton", description: "重试上传", help: uploaded, target: uploaded
))
precondition(!isAttachmentUploadRetry(
    role: "AXButton", description: "重新尝试上传", help: "other.png", target: uploaded
))
precondition(!isAttachmentUploadRetry(
    role: "AXStaticText", description: "重新尝试上传", help: uploaded, target: uploaded
))

precondition(isAttachmentUploadWarning(
    role: "AXStaticText", value: "warning", help: uploaded, target: uploaded
))
precondition(isAttachmentUploadWarning(
    role: "AXStaticText", value: "警告", help: uploaded, target: uploaded
))
precondition(!isAttachmentUploadWarning(
    role: "AXStaticText", value: "warning", help: "other.png", target: uploaded
))
precondition(!isAttachmentUploadWarning(
    role: "AXImage", value: "warning", help: uploaded, target: uploaded
))

func submitBudget(_ count: Int, maclator: Bool = true, waiting: Bool = false) -> TimeInterval {
    BridgeDaemon.submitSliceSeconds(usesNativeLauncher: maclator, otherSessionWaiting: waiting, fileCount: count)
}
precondition(submitBudget(0) == 25 && submitBudget(0, waiting: true) == 18)
precondition(submitBudget(0, maclator: false) == 18 && submitBudget(0, maclator: false, waiting: true) == 12)
precondition(submitBudget(1, maclator: false) == 45 && submitBudget(1) == 75)
precondition(submitBudget(6, waiting: true) == 155 && submitBudget(10) < 240)
precondition(submitBudget(11) == submitBudget(10))
precondition(submitBudget(6, maclator: false) > submitBudget(1, maclator: false))

let original: Set<String> = ["case-0.png", "case-0"]
let copied: Set<String> = ["case-0-1.png"]
precondition(attachmentAppeared(names: ["case-0-1.png"], before: [original], after: [original, copied]))
precondition(!attachmentAppeared(names: ["case-0-1.png"], before: [copied], after: [original, copied]))
precondition(!attachmentAppeared(names: ["case-0.png", "case-0"], before: [original], after: [original]))
precondition(attachmentAppeared(names: ["case-0.png", "case-0"], before: [], after: [["case-0"]]))

print("Attachment upload state parsing passed")
