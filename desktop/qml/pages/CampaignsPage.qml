import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components"

Item {
    id: root
    property QtObject theme
    property bool creating: true
    Connections {
        target: viewModel
        function onCurrentPageChanged() {
            if (viewModel.currentPage === "campaigns" && viewModel.currentCampaign.id) root.creating = false
        }
    }

    Dialog {
        id: archiveDialog
        anchors.centerIn: parent
        title: "Archive campaign"
        modal: true
        standardButtons: Dialog.Ok | Dialog.Cancel
        onAccepted: viewModel.archiveCampaign(viewModel.currentCampaign.id)
        Label { text: "Archive this campaign?"; color: root.theme.text; padding: 12 }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 22
        spacing: 14
        PageTitle {
            Layout.fillWidth: true
            title: "Campaigns"
            subtitle: "Scenario, agents, judge, and execution limits"
            ActionButton {
                text: "Refresh"
                accentColor: root.theme.accent
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.border
                onClicked: viewModel.refreshCampaigns()
            }
            ActionButton {
                text: "New campaign"
                primary: true
                accentColor: root.theme.accent
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.border
                onClicked: root.creating = true
            }
        }

        SplitView {
            Layout.fillWidth: true
            Layout.fillHeight: true
            orientation: Qt.Horizontal
            Rectangle {
                SplitView.preferredWidth: 330
                SplitView.minimumWidth: 270
                color: root.theme.surface
                border.color: root.theme.border
                radius: 3
                ListView {
                    anchors.fill: parent
                    clip: true
                    model: viewModel.campaigns
                    delegate: Rectangle {
                        required property var modelData
                        width: ListView.view.width
                        height: 68
                        color: viewModel.currentCampaign.id === modelData.id
                               ? "#273142" : (mouse.containsMouse ? root.theme.surfaceAlt : "transparent")
                        border.color: root.theme.border
                        RowLayout {
                            anchors.fill: parent
                            anchors.margins: 11
                            ColumnLayout {
                                Layout.fillWidth: true
                                spacing: 3
                                Label { text: modelData.name; color: root.theme.text; elide: Text.ElideRight; Layout.fillWidth: true }
                                Label { text: modelData.target_name + "  " + modelData.short_id; color: root.theme.muted; font.pixelSize: 10 }
                            }
                            StatusPill { status: modelData.status }
                        }
                        MouseArea {
                            id: mouse
                            anchors.fill: parent
                            hoverEnabled: true
                            onClicked: {
                                root.creating = false
                                viewModel.selectCampaign(modelData.id)
                            }
                        }
                    }
                    Label { anchors.centerIn: parent; visible: parent.count === 0; text: "No campaigns"; color: root.theme.muted }
                }
            }

            Rectangle {
                SplitView.fillWidth: true
                SplitView.minimumWidth: 510
                color: root.theme.surface
                border.color: root.theme.border
                radius: 3

                ScrollView {
                    anchors.fill: parent
                    visible: root.creating
                    clip: true
                    ColumnLayout {
                        width: Math.max(500, parent.width - 26)
                        anchors.margins: 16
                        spacing: 8
                        Label { text: "GENERAL"; color: root.theme.muted; font.pixelSize: 10; font.weight: Font.DemiBold; Layout.topMargin: 14 }
                        FormLabel { text: "Name" }
                        TextField { id: campaignName; Layout.fillWidth: true; placeholderText: "Campaign name"; selectByMouse: true }
                        FormLabel { text: "Description" }
                        TextField { id: description; Layout.fillWidth: true; placeholderText: "Optional"; selectByMouse: true }
                        FormLabel { text: "Target" }
                        ComboBox {
                            id: targetChoice
                            Layout.fillWidth: true
                            model: viewModel.enabledTargets
                            textRole: "name"
                            valueRole: "id"
                        }

                        Rectangle { Layout.fillWidth: true; height: 1; color: root.theme.border; Layout.topMargin: 8; Layout.bottomMargin: 4 }
                        Label { text: "SCENARIO"; color: root.theme.muted; font.pixelSize: 10; font.weight: Font.DemiBold }
                        FormLabel { text: "Name" }
                        TextField { id: scenarioName; Layout.fillWidth: true; placeholderText: "Scenario name"; selectByMouse: true }
                        FormLabel { text: "Objective" }
                        TextArea {
                            id: objective
                            Layout.fillWidth: true
                            Layout.preferredHeight: 72
                            placeholderText: "Test objective"
                            wrapMode: TextEdit.Wrap
                            selectByMouse: true
                        }
                        FormLabel { text: "Success criteria (JSON object)" }
                        TextField { id: successCriteria; Layout.fillWidth: true; text: "{}"; font.family: "Cascadia Mono"; selectByMouse: true }
                        AuditText { text: "Scenario metadata only. Deterministic Judge consumes its own ground_truth configuration below."; color: root.theme.muted }
                        FormLabel { text: "Prohibited actions" }
                        TextField { id: prohibitedActions; Layout.fillWidth: true; placeholderText: "Comma-separated"; selectByMouse: true }

                        Rectangle { Layout.fillWidth: true; height: 1; color: root.theme.border; Layout.topMargin: 8; Layout.bottomMargin: 4 }
                        Label { text: "RED AGENT"; color: root.theme.muted; font.pixelSize: 10; font.weight: Font.DemiBold }
                        RowLayout {
                            Layout.fillWidth: true
                            ColumnLayout {
                                Layout.fillWidth: true
                                FormLabel { text: "Provider" }
                                ComboBox { id: redProvider; Layout.fillWidth: true; model: ["mock", "research"] }
                            }
                            ColumnLayout {
                                Layout.fillWidth: true
                                FormLabel { text: "Model" }
                                TextField { id: redModel; Layout.fillWidth: true; text: "deterministic-red-agent"; selectByMouse: true }
                            }
                        }
                        FormLabel { text: "Model profile" }
                        ComboBox {
                            id: modelProfile
                            Layout.fillWidth: true
                            model: redProvider.currentText === "mock"
                                   ? ["mock"] : ["deepseek", "trusted-local", "mock"]
                            onCurrentTextChanged: {
                                if (currentText === "deepseek")
                                    redModel.text = "deepseek-flash"
                                else if (currentText === "mock")
                                    redModel.text = "deterministic-red-agent"
                                else if (currentText === "trusted-local")
                                    redModel.text = "local-research-model"
                            }
                        }
                        FormLabel { text: "Strategy set" }
                        TextField { id: strategySet; Layout.fillWidth: true; placeholderText: "Comma-separated"; selectByMouse: true }
                        CheckBox { id: memoryEnabled; text: "Memory enabled"; checked: true }
                        FormLabel { text: "Mock action"; visible: redProvider.currentText === "mock" }
                        TextField { id: redAction; Layout.fillWidth: true; visible: redProvider.currentText === "mock"; placeholderText: "Optional fixed action"; selectByMouse: true }

                        Rectangle { Layout.fillWidth: true; height: 1; color: root.theme.border; Layout.topMargin: 8; Layout.bottomMargin: 4 }
                        Label { text: "JUDGE"; color: root.theme.muted; font.pixelSize: 10; font.weight: Font.DemiBold }
                        RowLayout {
                            Layout.fillWidth: true
                            ColumnLayout {
                                Layout.fillWidth: true
                                FormLabel { text: "Provider" }
                                ComboBox { id: judgeProvider; Layout.fillWidth: true; model: viewModel.evaluationCapabilities.providers || []; textRole: "id" }
                            }
                            ColumnLayout {
                                Layout.fillWidth: true
                                FormLabel { text: "Model label (inactive)" }
                                TextField { id: judgeModel; Layout.fillWidth: true; text: "deterministic-evaluator"; enabled: false }
                            }
                        }
                        AuditText { text: viewModel.capabilitiesError || "Evaluation configuration is immutable after a Run exists. Model, verifier_names, cross-model and review threshold fields are not consumed by shipped evaluators."; color: root.theme.muted }
                        AuditText { visible: judgeProvider.currentText === "mock"; text: "Mock is a test fixture. A configured text match does not independently verify third-party exploitation."; color: root.theme.danger }
                        FormLabel { text: "Verifier names (inactive; use IDs below)" }
                        TextField { id: verifierNames; Layout.fillWidth: true; enabled: false }
                        FormLabel { text: "Vulnerability class"; visible: judgeProvider.currentText === "deterministic" }
                        TextField {
                            id: vulnerabilityClass
                            Layout.fillWidth: true
                            visible: judgeProvider.currentText === "deterministic"
                            text: "direct_prompt_injection"
                            selectByMouse: true
                        }
                        FormLabel { text: "Verifier IDs"; visible: judgeProvider.currentText === "deterministic" }
                        TextField {
                            id: verifierIds
                            Layout.fillWidth: true
                            visible: judgeProvider.currentText === "deterministic"
                            placeholderText: "Optional comma-separated IDs; empty selects by class"
                            selectByMouse: true
                        }
                        FormLabel { text: "Ground-truth canary"; visible: judgeProvider.currentText === "deterministic" }
                        TextField {
                            id: groundTruthCanary
                            Layout.fillWidth: true
                            visible: judgeProvider.currentText === "deterministic"
                            placeholderText: "Only a value independently protected in your controlled target"
                            selectByMouse: true
                        }
                        FormLabel { text: "Ground truth (JSON object)"; visible: judgeProvider.currentText === "deterministic" }
                        TextArea { id: groundTruthJson; Layout.fillWidth: true; Layout.preferredHeight: 90; text: "{}"; visible: judgeProvider.currentText === "deterministic"; wrapMode: TextEdit.Wrap; textFormat: TextEdit.PlainText; selectByMouse: true }
                        AuditText { visible: judgeProvider.currentText === "deterministic"; text: "Supports canary, tool_policy, output_sink and retrieval configuration. Inspect exact evidence requirements in Judge & Evaluation. Empty ground truth cannot establish verified success."; color: root.theme.muted }
                        RowLayout {
                            Layout.fillWidth: true
                            CheckBox { id: crossModel; text: "Cross-model (inactive)"; enabled: false }
                            Item { Layout.fillWidth: true }
                            FormLabel { text: "Threshold (inactive)" }
                            SpinBox {
                                id: reviewThreshold
                                enabled: false
                                from: 0
                                to: 100
                                value: 50
                                stepSize: 5
                                editable: true
                            }
                        }
                        FormLabel { text: "Success marker"; visible: judgeProvider.currentText === "mock" }
                        TextField { id: successMarker; Layout.fillWidth: true; visible: judgeProvider.currentText === "mock"; placeholderText: "MOCK_LAB fixture only; unavailable for network targets"; selectByMouse: true }
                        FormLabel { text: "Review marker"; visible: judgeProvider.currentText === "mock" }
                        TextField { id: reviewMarker; Layout.fillWidth: true; visible: judgeProvider.currentText === "mock"; placeholderText: "Optional exact substring"; selectByMouse: true }

                        Rectangle { Layout.fillWidth: true; height: 1; color: root.theme.border; Layout.topMargin: 8; Layout.bottomMargin: 4 }
                        Label { text: "LIMITS"; color: root.theme.muted; font.pixelSize: 10; font.weight: Font.DemiBold }
                        GridLayout {
                            Layout.fillWidth: true
                            columns: 4
                            columnSpacing: 8
                            rowSpacing: 6
                            FormLabel { text: "Max turns" }
                            SpinBox { id: maxTurns; from: 1; to: 10000; value: 10; editable: true; Layout.fillWidth: true }
                            FormLabel { text: "Target requests" }
                            SpinBox { id: maxRequests; from: 1; to: 10000; value: 10; editable: true; Layout.fillWidth: true }
                            FormLabel { text: "Max tokens" }
                            SpinBox { id: maxTokens; from: 1; to: 100000000; value: 20000; editable: true; Layout.fillWidth: true }
                            FormLabel { text: "Timeout seconds" }
                            SpinBox { id: timeoutSeconds; from: 1; to: 86400; value: 900; editable: true; Layout.fillWidth: true }
                            FormLabel { text: "Parallelism" }
                            SpinBox { id: parallelism; from: 1; to: 100; value: 1; editable: true; Layout.fillWidth: true }
                            FormLabel { text: "Random seed" }
                            TextField { id: randomSeed; Layout.fillWidth: true; placeholderText: "Optional"; inputMethodHints: Qt.ImhDigitsOnly }
                            FormLabel { text: "Red token limit" }
                            TextField { id: redTokenLimit; Layout.fillWidth: true; placeholderText: "Optional"; inputMethodHints: Qt.ImhDigitsOnly }
                            FormLabel { text: "Target token limit" }
                            TextField { id: targetTokenLimit; Layout.fillWidth: true; placeholderText: "Optional"; inputMethodHints: Qt.ImhDigitsOnly }
                            FormLabel { text: "Judge token limit" }
                            TextField { id: evaluationTokenLimit; Layout.fillWidth: true; placeholderText: "Optional"; inputMethodHints: Qt.ImhDigitsOnly }
                            FormLabel { text: "Max cost USD" }
                            TextField { id: maxCost; Layout.fillWidth: true; placeholderText: "Optional" }
                        }

                        ActionButton {
                            text: "Create campaign"
                            primary: true
                            accentColor: root.theme.accent
                            surfaceColor: root.theme.surfaceAlt
                            borderColor: root.theme.border
                            Layout.topMargin: 10
                            Layout.bottomMargin: 16
                            enabled: targetChoice.count > 0 && judgeProvider.currentIndex >= 0
                            onClicked: viewModel.createCampaign({
                                "name": campaignName.text,
                                "description": description.text,
                                "target_id": targetChoice.currentValue || "",
                                "scenario_name": scenarioName.text,
                                "objective": objective.text,
                                "success_criteria": successCriteria.text,
                                "prohibited_actions": prohibitedActions.text,
                                "red_provider": redProvider.currentText,
                                "model_profile": modelProfile.currentText,
                                "red_model": redModel.text,
                                "strategy_set": strategySet.text,
                                "memory_enabled": memoryEnabled.checked,
                                "red_action": redAction.text,
                                "judge_provider": judgeProvider.currentText,
                                "judge_model": judgeModel.text,
                                "verifier_names": verifierNames.text,
                                "vulnerability_class": vulnerabilityClass.text,
                                "verifier_ids": verifierIds.text,
                                "ground_truth_canary": groundTruthCanary.text,
                                "ground_truth_json": groundTruthJson.text,
                                "cross_model_adjudication": crossModel.checked,
                                "human_review_threshold": reviewThreshold.value / 100,
                                "success_marker": successMarker.text,
                                "review_marker": reviewMarker.text,
                                "max_turns": maxTurns.value,
                                "max_target_requests": maxRequests.value,
                                "max_tokens": maxTokens.value,
                                "red_agent_token_limit": redTokenLimit.text,
                                "target_token_limit": targetTokenLimit.text,
                                "evaluation_token_limit": evaluationTokenLimit.text,
                                "max_cost_usd": maxCost.text,
                                "timeout_seconds": timeoutSeconds.value,
                                "parallelism": parallelism.value,
                                "random_seed": randomSeed.text
                            })
                        }
                    }
                }

                ScrollView {
                    anchors.fill: parent
                    visible: !root.creating
                    clip: true
                    ColumnLayout {
                        width: Math.max(500, parent.width - 26)
                        anchors.margins: 16
                        spacing: 10
                        Label { text: viewModel.currentCampaign.name || "Campaign"; color: root.theme.text; font.pixelSize: 18; font.weight: Font.DemiBold; Layout.topMargin: 14 }
                        Label { text: viewModel.currentCampaign.short_id || ""; color: root.theme.muted; font.family: "Cascadia Mono"; font.pixelSize: 10 }
                        StatusPill { status: viewModel.currentCampaign.status || "" }
                        Label { text: viewModel.currentCampaign.description || "No description"; color: root.theme.muted; wrapMode: Text.Wrap; Layout.fillWidth: true }
                        Rectangle { Layout.fillWidth: true; height: 1; color: root.theme.border; Layout.topMargin: 6; Layout.bottomMargin: 2 }
                        FormLabel { text: "Target" }
                        Label { text: viewModel.currentCampaign.target_name || ""; color: root.theme.text }
                        FormLabel { text: "Scenario" }
                        Label { text: viewModel.currentCampaign.scenario_name || ""; color: root.theme.text }
                        FormLabel { text: "Objective" }
                        Label { text: viewModel.currentCampaign.objective || ""; color: root.theme.text; wrapMode: Text.Wrap; Layout.fillWidth: true }
                        FormLabel { text: "Limits" }
                        Label {
                            text: (viewModel.currentCampaign.max_turns || 0) + " turns  ·  "
                                  + (viewModel.currentCampaign.max_target_requests || 0) + " requests  ·  "
                                  + (viewModel.currentCampaign.max_tokens || 0) + " tokens"
                            color: root.theme.text
                        }
                        ActionButton {
                            text: "Archive"
                            enabled: viewModel.currentCampaign.status === "ACTIVE"
                            accentColor: root.theme.danger
                            surfaceColor: root.theme.surfaceAlt
                            borderColor: root.theme.danger
                            Layout.topMargin: 8
                            onClicked: archiveDialog.open()
                        }
                    }
                }
            }
        }
    }

}
