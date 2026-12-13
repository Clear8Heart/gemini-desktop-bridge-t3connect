let uploaded = "771f9ae7.png"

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

print("Attachment upload state parsing passed")
