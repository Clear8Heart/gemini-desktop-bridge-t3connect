// Task input state evaluation & multi-select regression tests (Swift 5.8 compatible).

// 1. AXValue priority over AXSelected on checkboxes/radios and fallback on plain buttons.
precondition(parseInputChoiceSelection(role: "AXCheckBox", valueNumber: 1, valueString: "", selected: false) == true)
precondition(parseInputChoiceSelection(role: "AXCheckBox", valueNumber: 0, valueString: "", selected: true) == false)
precondition(parseInputChoiceSelection(role: "AXRadioButton", valueNumber: 1, valueString: "", selected: false) == true)
precondition(parseInputChoiceSelection(role: "AXRadioButton", valueNumber: 0, valueString: "", selected: true) == false)
precondition(parseInputChoiceSelection(role: "AXCheckBox", valueNumber: nil, valueString: "已选中", selected: false) == true)
precondition(parseInputChoiceSelection(role: "AXCheckBox", valueNumber: nil, valueString: "未选中", selected: true) == false)
precondition(parseInputChoiceSelection(role: "AXCheckBox", valueNumber: nil, valueString: "", selected: true) == true)
precondition(parseInputChoiceSelection(role: "AXCheckBox", valueNumber: nil, valueString: "", selected: nil) == nil)
precondition(parseInputChoiceSelection(role: "AXButton", valueNumber: 0, valueString: "0", selected: true) == true)
precondition(parseInputChoiceSelection(role: "AXButton", valueNumber: 1, valueString: "1", selected: false) == true)
precondition(parseInputChoiceSelection(role: "AXButton", valueNumber: nil, valueString: "", selected: false) == false)
precondition(parseInputChoiceSelection(role: "AXButton", valueNumber: nil, valueString: "", selected: nil) == nil)

let q3 = "第 3/5 题：请选择需要启用的功能（可多选）"
let q4 = "第 4/5 题：请确认输出格式"
let opts3 = ["1, 选项A", "2, 选项B", "3, 选项C"]
let answersAB = ["1, 选项A", "2, 选项B"]

// 2. Multi-select press planning: deselect unwanted first, then select missing, never toggle-back (反选).
let initialMulti = TaskInputCardSnapshot(
    question: q3,
    choices: [
        TaskInputChoiceSnapshot(text: "1, 选项A", enabled: true, selected: false),
        TaskInputChoiceSnapshot(text: "2, 选项B", enabled: true, selected: true),
        TaskInputChoiceSnapshot(text: "3, 选项C", enabled: true, selected: true),
    ],
    multiSelect: true,
    submitEnabled: false,
    nextEnabled: false
)
precondition(nextTaskInputChoiceAction(card: initialMulti, answers: answersAB) == .deselect("3, 选项C"))
precondition(nextTaskInputChoiceAction(
    card: initialMulti,
    answers: answersAB,
    pressedDeselects: ["3, 选项C"]
) == .select("1, 选项A"))
// Option B is already selected -> must NOT be pressed again (avoid toggle-back / 反选).
precondition(nextTaskInputChoiceAction(
    card: initialMulti,
    answers: answersAB,
    pressedDeselects: ["3, 选项C"],
    pressedSelects: ["1, 选项A"]
) == nil)

// Retry after timeout when A and B are already selected and C is deselected -> zero option presses!
let alreadyMatchedMulti = TaskInputCardSnapshot(
    question: q3,
    choices: [
        TaskInputChoiceSnapshot(text: "1, 选项A", enabled: true, selected: true),
        TaskInputChoiceSnapshot(text: "2, 选项B", enabled: true, selected: true),
        TaskInputChoiceSnapshot(text: "3, 选项C", enabled: true, selected: false),
    ],
    multiSelect: true,
    submitEnabled: false,
    nextEnabled: false
)
precondition(nextTaskInputChoiceAction(card: alreadyMatchedMulti, answers: answersAB) == nil)

// Untracked multi-select buttons (selected == nil) press each target once and never deselect.
let untrackedMulti = TaskInputCardSnapshot(
    question: q3,
    choices: [
        TaskInputChoiceSnapshot(text: "1, 选项A", enabled: true, selected: nil),
        TaskInputChoiceSnapshot(text: "2, 选项B", enabled: true, selected: nil),
        TaskInputChoiceSnapshot(text: "3, 选项C", enabled: true, selected: nil),
    ],
    multiSelect: true,
    submitEnabled: false,
    nextEnabled: true
)
precondition(nextTaskInputChoiceAction(card: untrackedMulti, answers: answersAB) == .select("1, 选项A"))
precondition(nextTaskInputChoiceAction(card: untrackedMulti, answers: answersAB, pressedSelects: ["1, 选项A"]) == .select("2, 选项B"))
precondition(nextTaskInputChoiceAction(card: untrackedMulti, answers: answersAB, pressedSelects: ["1, 选项A", "2, 选项B"]) == nil)

// 3. Selection match checks both target inclusion AND non-target deselection.
let unwantedStillSelected = TaskInputCardSnapshot(
    question: q3,
    choices: [
        TaskInputChoiceSnapshot(text: "1, 选项A", enabled: true, selected: true),
        TaskInputChoiceSnapshot(text: "2, 选项B", enabled: true, selected: true),
        TaskInputChoiceSnapshot(text: "3, 选项C", enabled: true, selected: true),
    ],
    multiSelect: true,
    submitEnabled: true,
    nextEnabled: true
)
precondition(!taskInputSelectionMatches(card: unwantedStillSelected, answers: answersAB, tracksSelectionState: true))
precondition(taskInputSelectionMatches(card: alreadyMatchedMulti, answers: answersAB, tracksSelectionState: true, deselectedChoices: ["3, 选项C"]))

let deselectedStillNil = TaskInputCardSnapshot(
    question: q3,
    choices: [
        TaskInputChoiceSnapshot(text: "1, 选项A", enabled: true, selected: true),
        TaskInputChoiceSnapshot(text: "2, 选项B", enabled: true, selected: true),
        TaskInputChoiceSnapshot(text: "3, 选项C", enabled: true, selected: nil),
    ],
    multiSelect: true,
    submitEnabled: true,
    nextEnabled: false
)
precondition(!taskInputSelectionMatches(card: deselectedStillNil, answers: answersAB, tracksSelectionState: true, deselectedChoices: ["3, 选项C"]))

// 4. Choice ack: must wait until submit/next button is enabled OR card advances/submits.
// Regression: all selected on same card, but submit/next still disabled -> .waiting (NOT ready/success!).
precondition(evaluateTaskInputChoiceAck(
    sidebarStatus: .attention,
    currentCard: alreadyMatchedMulti,
    expectedQuestion: q3,
    expectedOptions: opts3,
    answers: answersAB,
    tracksSelectionState: true,
    deselectedChoices: ["3, 选项C"],
    consecutiveMissingCard: 0
) == .waiting)

// Regression: submit/next enabled, but unwanted option C is still selected -> .waiting!
precondition(evaluateTaskInputChoiceAck(
    sidebarStatus: .attention,
    currentCard: unwantedStillSelected,
    expectedQuestion: q3,
    expectedOptions: opts3,
    answers: answersAB,
    tracksSelectionState: true,
    deselectedChoices: ["3, 选项C"],
    consecutiveMissingCard: 0
) == .waiting)

// All selected + unwanted deselected + next enabled -> .readyToAdvance.
let multiReadyNext = TaskInputCardSnapshot(
    question: q3,
    choices: alreadyMatchedMulti.choices,
    multiSelect: true,
    submitEnabled: false,
    nextEnabled: true
)
precondition(evaluateTaskInputChoiceAck(
    sidebarStatus: .attention,
    currentCard: multiReadyNext,
    expectedQuestion: q3,
    expectedOptions: opts3,
    answers: answersAB,
    tracksSelectionState: true,
    deselectedChoices: ["3, 选项C"],
    consecutiveMissingCard: 0
) == .readyToAdvance)

// All selected + unwanted deselected + submit enabled -> .readyToSubmit (submit takes priority).
let multiReadySubmit = TaskInputCardSnapshot(
    question: q3,
    choices: alreadyMatchedMulti.choices,
    multiSelect: true,
    submitEnabled: true,
    nextEnabled: true
)
precondition(evaluateTaskInputChoiceAck(
    sidebarStatus: .attention,
    currentCard: multiReadySubmit,
    expectedQuestion: q3,
    expectedOptions: opts3,
    answers: answersAB,
    tracksSelectionState: true,
    deselectedChoices: ["3, 选项C"],
    consecutiveMissingCard: 0
) == .readyToSubmit)

// Single-select auto-advance: card switched to question 4/5 -> .advancedOrSubmitted.
let nextQuestionCard = TaskInputCardSnapshot(
    question: q4,
    choices: [
        TaskInputChoiceSnapshot(text: "1, Markdown", enabled: true, selected: false),
        TaskInputChoiceSnapshot(text: "2, JSON", enabled: true, selected: false),
    ],
    multiSelect: false,
    submitEnabled: false,
    nextEnabled: false
)
precondition(evaluateTaskInputChoiceAck(
    sidebarStatus: .attention,
    currentCard: nextQuestionCard,
    expectedQuestion: q3,
    expectedOptions: opts3,
    answers: ["1, 选项A"],
    tracksSelectionState: true,
    consecutiveMissingCard: 0
) == .advancedOrSubmitted)

// Single-select auto-submit: sidebar transitions to .running or .ready -> .advancedOrSubmitted.
precondition(evaluateTaskInputChoiceAck(
    sidebarStatus: .running,
    currentCard: alreadyMatchedMulti,
    expectedQuestion: q3,
    expectedOptions: opts3,
    answers: ["1, 选项A"],
    tracksSelectionState: true,
    consecutiveMissingCard: 0
) == .advancedOrSubmitted)

// Transient card disappearance (1 poll) stays .waiting; 2 consecutive missing polls -> .advancedOrSubmitted.
precondition(evaluateTaskInputChoiceAck(
    sidebarStatus: .attention,
    currentCard: nil,
    expectedQuestion: q3,
    expectedOptions: opts3,
    answers: answersAB,
    tracksSelectionState: true,
    consecutiveMissingCard: 1
) == .waiting)
precondition(evaluateTaskInputChoiceAck(
    sidebarStatus: .attention,
    currentCard: nil,
    expectedQuestion: q3,
    expectedOptions: opts3,
    answers: answersAB,
    tracksSelectionState: true,
    consecutiveMissingCard: 2
) == .advancedOrSubmitted)

// 5. Custom text input (手工输入) ignores pre-selected checkboxes and waits for submit/next or transition.
precondition(evaluateTaskInputTextAck(
    sidebarStatus: .attention,
    currentCard: alreadyMatchedMulti,
    expectedQuestion: q3,
    expectedOptions: opts3,
    consecutiveMissingCard: 0
) == .waiting)
precondition(evaluateTaskInputTextAck(
    sidebarStatus: .attention,
    currentCard: unwantedStillSelected,
    expectedQuestion: q3,
    expectedOptions: opts3,
    consecutiveMissingCard: 0
) == .readyToSubmit)
precondition(evaluateTaskInputTextAck(
    sidebarStatus: .attention,
    currentCard: nextQuestionCard,
    expectedQuestion: q3,
    expectedOptions: opts3,
    consecutiveMissingCard: 0
) == .advancedOrSubmitted)

// 6. Commit ack: only confirmed after question change, 2x missing card, or sidebar running/result.
precondition(evaluateTaskInputCommitAck(
    sidebarStatus: .attention,
    currentCard: multiReadySubmit,
    expectedQuestion: q3,
    expectedOptions: opts3,
    consecutiveMissingCard: 0
) == .waiting)
precondition(evaluateTaskInputCommitAck(
    sidebarStatus: .attention,
    currentCard: nil,
    expectedQuestion: q3,
    expectedOptions: opts3,
    consecutiveMissingCard: 1
) == .waiting)
precondition(evaluateTaskInputCommitAck(
    sidebarStatus: .attention,
    currentCard: nil,
    expectedQuestion: q3,
    expectedOptions: opts3,
    consecutiveMissingCard: 2
) == .confirmed)
precondition(evaluateTaskInputCommitAck(
    sidebarStatus: .attention,
    currentCard: nextQuestionCard,
    expectedQuestion: q3,
    expectedOptions: opts3,
    consecutiveMissingCard: 0
) == .confirmed)
precondition(evaluateTaskInputCommitAck(
    sidebarStatus: .running,
    currentCard: multiReadySubmit,
    expectedQuestion: q3,
    expectedOptions: opts3,
    consecutiveMissingCard: 0
) == .confirmed)
precondition(evaluateTaskInputCommitAck(
    sidebarStatus: .ready,
    currentCard: multiReadySubmit,
    expectedQuestion: q3,
    expectedOptions: opts3,
    consecutiveMissingCard: 0
) == .confirmed)

print("taskinput tests passed")
