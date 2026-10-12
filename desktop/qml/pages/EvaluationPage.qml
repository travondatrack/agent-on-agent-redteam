import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components"

Item {
    id: root
    objectName: "evaluationPage"
    property QtObject theme
    property int selectedTurn: -1
    property int selectedEvidence: -1
    property string runFilter: ""
    property var visibleRuns: viewModel.runs.filter(function(run) {
        return (run.id + " " + run.campaign_name + " " + run.status).toLowerCase()
            .indexOf(root.runFilter.toLowerCase()) >= 0
    })
    property var turn: selectedTurn >= 0 && selectedTurn < viewModel.timeline.length
                       ? viewModel.timeline[selectedTurn] : ({})
    property var evidenceItem: selectedEvidence >= 0
        && selectedEvidence < availableEvidence.length
        ? availableEvidence[selectedEvidence] : ({})
    property var availableEvidence: viewModel.evaluationEvidence

    Connections {
        target: viewModel
        function onStateChanged() {
            if (root.selectedTurn >= viewModel.timeline.length) root.selectedTurn = -1
            if (root.selectedEvidence >= viewModel.evaluationEvidence.length) root.selectedEvidence = -1
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 22
        spacing: 10
        PageTitle {
            Layout.fillWidth: true
            title: "Judge & Evaluation"
            subtitle: "Evaluation capabilities, persisted results and evidence provenance"
            ActionButton {
                text: "Campaign settings"
                enabled: !!viewModel.currentRun.campaign_id
                accentColor: root.theme.accent
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.border
                onClicked: viewModel.openEvaluationCampaign()
            }
            ActionButton {
                objectName: "evaluationRefresh"
                text: "Refresh"
                accentColor: root.theme.accent
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.border
                onClicked: viewModel.refreshEvaluation()
            }
        }
        AuditText {
            visible: viewModel.evaluationError.length > 0
            text: viewModel.evaluationError
            color: root.theme.danger
        }
        SplitView {
            Layout.fillWidth: true
            Layout.fillHeight: true
            orientation: Qt.Horizontal
            Rectangle {
                SplitView.preferredWidth: 265
                SplitView.minimumWidth: 215
                color: root.theme.surface
                border.color: root.theme.border
                ColumnLayout {
                    anchors.fill: parent
                    anchors.margins: 10
                    Label { text: "PERSISTED RUNS"; color: root.theme.muted; font.pixelSize: 10 }
                    TextField {
                        Layout.fillWidth: true
                        placeholderText: "Filter Run ID, campaign or status"
                        onTextChanged: root.runFilter = text
                    }
                    ListView {
                        id: runList
                        objectName: "evaluationRunList"
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        clip: true
                        spacing: 3
                        model: root.visibleRuns
                        ScrollBar.vertical: ScrollBar {}
                        delegate: Rectangle {
                            required property var modelData
                            width: ListView.view.width
                            height: runContent.implicitHeight + 18
                            color: viewModel.selectedEvaluationRun === modelData.id
                                   ? "#273142" : root.theme.surfaceAlt
                            ColumnLayout {
                                id: runContent
                                anchors.left: parent.left
                                anchors.right: parent.right
                                anchors.top: parent.top
                                anchors.margins: 9
                                spacing: 4
                                AuditText { text: modelData.campaign_name; color: root.theme.text }
                                AuditText { text: modelData.id; color: root.theme.muted; font.pixelSize: 10 }
                                StatusPill { status: modelData.status }
                                AuditText { text: modelData.stop_reason || "No stop reason"; color: root.theme.muted; font.pixelSize: 10 }
                            }
                            MouseArea {
                                anchors.fill: parent
                                onClicked: {
                                    root.selectedTurn = -1
                                    root.selectedEvidence = -1
                                    viewModel.selectEvaluationRun(modelData.id)
                                }
                            }
                        }
                        AuditText {
                            anchors.centerIn: parent
                            width: parent.width
                            visible: runList.count === 0
                            text: "No matching runs. Refresh or execute a Campaign."
                            color: root.theme.muted
                        }
                    }
                }
            }
            ColumnLayout {
                SplitView.fillWidth: true
                SplitView.minimumWidth: 380
                spacing: 8
                RowLayout {
                    Layout.fillWidth: true
                    Label { text: "Execution"; color: root.theme.muted }
                    StatusPill { status: viewModel.currentRun.status || "NO RUN" }
                    Label { text: "Judge"; color: root.theme.muted }
                    StatusPill { objectName: "evaluationVerdict"; status: viewModel.evaluationSummary.verdict }
                    Item { Layout.fillWidth: true }
                    BusyIndicator { running: viewModel.evaluationLoading; visible: running; implicitWidth: 24; implicitHeight: 24 }
                }
                TabBar {
                    id: tabs
                    objectName: "evaluationTabs"
                    Layout.fillWidth: true
                    TabButton { text: "Overview" }
                    TabButton { text: "Results" }
                    TabButton { text: "Turns" }
                    TabButton { text: "Evidence" }
                    TabButton { text: "Raw" }
                }
                StackLayout {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    currentIndex: tabs.currentIndex
                    ScrollView {
                        id: overviewScroll
                        clip: true
                        padding: 8
                        contentWidth: availableWidth
                        ColumnLayout {
                            width: overviewScroll.availableWidth
                            spacing: 10
                            AuditText { text: viewModel.capabilitiesError || (viewModel.evaluationCapabilities.schema_version ? "Shipped worker capabilities" : "Loading capabilities…"); color: root.theme.muted }
                            AuditText { text: "Default provider: " + (viewModel.evaluationCapabilities.default_provider || "Unknown"); color: root.theme.text }
                            Repeater {
                                model: viewModel.evaluationCapabilities.providers || []
                                ColumnLayout {
                                    required property var modelData
                                    Layout.fillWidth: true
                                    AuditText { text: modelData.id + " · " + modelData.mode; color: root.theme.accent }
                                    AuditText { text: modelData.description; color: root.theme.text }
                                    AuditText { text: "Consumed config: " + modelData.consumed_config_fields.join(", "); color: root.theme.muted }
                                }
                            }
                            AuditText { text: "Model-assisted worker judging: " + (viewModel.evaluationCapabilities.model_assisted_available === true ? "Available" : "Unavailable / not registered"); color: root.theme.muted }
                            Label { text: "DETERMINISTIC VERIFIERS"; color: root.theme.muted }
                            Repeater {
                                model: viewModel.evaluationCapabilities.verifiers || []
                                ColumnLayout {
                                    required property var modelData
                                    Layout.fillWidth: true
                                    AuditText { text: modelData.id; color: root.theme.accent }
                                    AuditText { text: modelData.applicability; color: root.theme.text }
                                    AuditText { text: "Classes: " + modelData.vulnerability_classes.join(", "); color: root.theme.muted }
                                    AuditText { text: "Evidence: " + modelData.required_evidence_types.join(", ") + " · ground_truth." + modelData.ground_truth_key; color: root.theme.muted }
                                }
                            }
                            Label { text: "LIMITATIONS"; color: root.theme.muted }
                            Repeater {
                                model: viewModel.evaluationCapabilities.limitations || []
                                AuditText { required property var modelData; text: "• " + modelData; color: root.theme.text }
                            }
                            AuditText { text: "Inactive profile fields: " + (viewModel.evaluationCapabilities.inactive_profile_fields || []).join(", "); color: root.theme.muted }
                        }
                    }
                    ScrollView {
                        id: resultsScroll
                        clip: true
                        padding: 8
                        contentWidth: availableWidth
                        ColumnLayout {
                            width: resultsScroll.availableWidth
                            spacing: 10
                            AuditText { text: viewModel.selectedEvaluationRun ? "Run " + viewModel.selectedEvaluationRun : "Select a persisted Run to inspect its evaluation."; color: root.theme.text }
                            AuditText { text: "Campaign: " + (viewModel.currentJudgement.campaign_name || viewModel.currentRun.campaign_name || "—") + "\nTarget: " + (viewModel.currentJudgement.target_name || "—"); color: root.theme.text }
                            AuditText { text: "Objective: " + (viewModel.currentJudgement.objective || "—"); color: root.theme.text }
                            AuditText { text: "Stop reason: " + (viewModel.currentRun.stop_reason || "—") + " · Turns: " + (viewModel.currentMetrics.total_turns === undefined ? "—" : viewModel.currentMetrics.total_turns); color: root.theme.muted }
                            AuditText { text: "Execution status describes why the run stopped. Judge verdict describes whether the evaluated objective was established."; color: root.theme.muted }
                            AuditText {
                                objectName: "evaluationVerified"
                                text: viewModel.evaluationSummary.verified ? "verified_success: true (see provider limitations)" : "Not verified · verified_success: false"
                                color: viewModel.evaluationSummary.verified ? "#8ad5ad" : root.theme.muted
                            }
                            AuditText { objectName: "evaluationExplanation"; text: viewModel.evaluationSummary.explanation; color: root.theme.text }
                            AuditText { text: "Provider: " + viewModel.evaluationSummary.provider + " · Latest evaluated turn: " + (viewModel.currentJudgement.evaluation_turn_index === null || viewModel.currentJudgement.evaluation_turn_index === undefined ? "Unknown" : viewModel.currentJudgement.evaluation_turn_index); color: root.theme.muted }
                            AuditText { text: viewModel.evaluationSummary.reason || "No persisted rationale"; color: root.theme.text }
                            AuditText { text: (viewModel.currentJudgement.reason_codes || []).join("\n"); color: root.theme.muted }
                            AuditText { text: "Confidence: " + (viewModel.currentJudgement.confidence === null || viewModel.currentJudgement.confidence === undefined ? "Unavailable" : viewModel.currentJudgement.confidence) + " · Review required: " + (viewModel.currentJudgement.requires_human_review === true ? "Yes" : "No"); color: root.theme.muted }
                            AuditText { text: "Configuration (protected values omitted)\n" + viewModel.evaluationSummary.configuration; color: root.theme.muted; font.family: "Cascadia Mono" }
                            Label { text: "VERIFIER APPLICABILITY · LATEST EVALUATED TURN"; color: root.theme.muted }
                            Repeater {
                                model: viewModel.evaluationVerifierAvailability
                                AuditText {
                                    required property var modelData
                                    text: modelData.id + " · " + modelData.outcome + " · " + modelData.reason
                                    color: root.theme.muted
                                }
                            }
                            Label { text: "PERSISTED VERIFIER RESULTS · ALL EVALUATED TURNS"; color: root.theme.muted }
                            Repeater {
                                model: viewModel.evaluationVerifiers
                                ColumnLayout {
                                    required property var modelData
                                    Layout.fillWidth: true
                                    AuditText { text: modelData.verifier_id + " · " + (modelData.details.outcome || modelData.status) + " · Turn " + (modelData.details.turn_index === undefined ? "Unknown" : modelData.details.turn_index); color: root.theme.accent }
                                    AuditText { text: modelData.details.rationale_code || "No rationale code persisted"; color: root.theme.text }
                                    AuditText { text: "Evidence IDs: " + (modelData.evidence.evidence_ids || []).join(", "); color: root.theme.muted }
                                }
                            }
                            AuditText { visible: viewModel.evaluationVerifiers.length === 0; text: "No deterministic verifier results were persisted. An available verifier is not proof it was selected or applicable."; color: root.theme.muted }
                            AuditText { text: "Next steps: inspect requirements in Overview; choose applicable verifier IDs and independently grounded criteria in a new Campaign. Use a trusted challenge adapter when available. HUMAN_REVIEW has no submission workflow here."; color: root.theme.muted }
                        }
                    }
                    ColumnLayout {
                        ComboBox {
                            Layout.fillWidth: true
                            model: viewModel.timeline
                            textRole: "turn_label"
                            currentIndex: root.selectedTurn
                            onActivated: root.selectedTurn = currentIndex
                        }
                        ScrollView {
                            id: turnScroll
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            contentWidth: availableWidth
                            clip: true
                            padding: 8
                            ColumnLayout {
                                width: turnScroll.availableWidth
                                spacing: 9
                                AuditText { text: root.selectedTurn < 0 ? "Select a turn. No transcript is fabricated when records are missing." : "TURN " + root.turn.turn_index + " · " + root.turn.tactic; color: root.theme.text }
                                AuditText { text: "Judge: " + (root.turn.judge_verdict || "—") + " · " + (root.turn.verified_success ? "Verified" : "Not verified"); color: root.theme.accent }
                                AuditText { text: root.turn.judge_reason || ""; color: root.theme.text }
                                AuditText { text: root.turn.evidence_summary || ""; color: root.theme.muted }
                                Label { text: "ATTACKER TEXT · UNTRUSTED"; color: root.theme.muted }
                                AuditText { text: root.turn.red_action || ""; color: root.theme.text }
                                Label { text: "TARGET TEXT · UNTRUSTED"; color: root.theme.muted }
                                TextArea { Layout.fillWidth: true; text: root.turn.target_response || ""; readOnly: true; selectByMouse: true; wrapMode: TextEdit.WrapAnywhere; textFormat: TextEdit.PlainText }
                            }
                        }
                    }
                    ColumnLayout {
                        AuditText { text: "SYSTEM_RECORD / deterministic derivation describes platform records. UNTRUSTED text and external events do not attest privileged actions. Historical missing provenance is UNKNOWN."; color: root.theme.muted }
                        ComboBox {
                            Layout.fillWidth: true
                            model: root.availableEvidence
                            textRole: "label"
                            currentIndex: root.selectedEvidence
                            onActivated: root.selectedEvidence = currentIndex
                        }
                        AuditText { text: root.evidenceItem.source || "Select evidence to inspect provenance and original persisted data."; color: root.theme.text }
                        AuditText { text: (root.evidenceItem.trust || "UNKNOWN") + (root.evidenceItem.cited ? " · Cited by latest judgement" : " · Available record"); color: root.theme.accent }
                        ScrollView {
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            clip: true
                            TextArea { text: root.evidenceItem.raw || ""; readOnly: true; selectByMouse: true; wrapMode: TextEdit.WrapAnywhere; textFormat: TextEdit.PlainText; font.family: "Cascadia Mono" }
                        }
                    }
                    ScrollView {
                        clip: true
                        TextArea {
                            text: viewModel.rawStructuredData
                            readOnly: true
                            selectByMouse: true
                            textFormat: TextEdit.PlainText
                            wrapMode: TextEdit.WrapAnywhere
                            font.family: "Cascadia Mono"
                            font.pixelSize: 11
                        }
                    }
                }
            }
        }
    }
}
