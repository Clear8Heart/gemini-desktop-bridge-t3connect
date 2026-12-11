let uploaded = "771f9ae7.png"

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
