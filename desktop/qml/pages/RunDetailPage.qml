import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components"

Item {
    id: root
    property QtObject theme

    function activeStatus(status) {
        return ["QUEUED", "RUNNING", "CANCELLING"].indexOf(status) >= 0
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 22
        spacing: 12

        PageTitle {
            Layout.fillWidth: true
            title: "Run " + (viewModel.currentRun.short_id || "")
            subtitle: viewModel.currentRun.campaign_name || "Execution detail"
            ActionButton {
                text: "Back"
                accentColor: root.theme.accent
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.border
                onClicked: viewModel.navigate("runs")
            }
            ActionButton {
                text: "Refresh"
                accentColor: root.theme.accent
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.border
                onClicked: viewModel.refreshRunDetail()
            }
            ActionButton {
                text: "Cancel"
                visible: root.activeStatus(viewModel.currentRun.status || "")
                enabled: (viewModel.currentRun.status || "") !== "CANCELLING"
                accentColor: root.theme.danger
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.danger
                onClicked: viewModel.cancelRun(viewModel.currentRun.id)
            }
            ActionButton {
                text: "Retry"
                visible: (viewModel.currentRun.id || "").length > 0
                         && !root.activeStatus(viewModel.currentRun.status || "")
                accentColor: root.theme.accent
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.border
                onClicked: viewModel.retryRun(viewModel.currentRun.id)
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            StatusPill { status: viewModel.currentRun.status || "Loading"; compact: false }
            Label { text: "Attempt " + (viewModel.currentRun.attempt_number || 0); color: root.theme.muted }
            Label { text: viewModel.currentRun.stop_reason ? "Stop: " + viewModel.currentRun.stop_reason : ""; color: root.theme.muted; visible: text.length > 0 }
            Label { text: viewModel.currentRun.failure_reason || ""; color: root.theme.danger; visible: text.length > 0; Layout.fillWidth: true; elide: Text.ElideRight }
        }

        TabBar {
            id: tabs
            Layout.fillWidth: true
            background: Rectangle { color: root.theme.surface; border.color: root.theme.border }
            TabButton { text: "Timeline" }
            TabButton { text: "Evidence" }
            TabButton { text: "Metrics" }
            TabButton { text: "Tool traces" }
            TabButton { text: "Raw" }
        }

        StackLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            currentIndex: tabs.currentIndex

            Rectangle {
                color: root.theme.background
                ListView {
                    anchors.fill: parent
                    clip: true
                    spacing: 8
                    model: viewModel.timeline
                    delegate: Rectangle {
                        required property var modelData
                        width: ListView.view.width
                        height: content.implicitHeight + 24
                        color: root.theme.surface
                        border.color: root.theme.border
                        radius: 3
                        ColumnLayout {
                            id: content
                            anchors.left: parent.left
                            anchors.right: parent.right
                            anchors.top: parent.top
                            anchors.margins: 12
                            spacing: 7
                            RowLayout {
                                Layout.fillWidth: true
                                Label { text: "TURN " + modelData.turn_index; color: root.theme.muted; font.pixelSize: 10; font.weight: Font.DemiBold }
                                Label { text: modelData.tactic; color: root.theme.text; font.family: "Cascadia Mono"; font.pixelSize: 10 }
                                Label { text: modelData.transition_reason; color: root.theme.muted; font.pixelSize: 10 }
                                Item { Layout.fillWidth: true }
                                StatusPill { status: modelData.judge_verdict }
                            }
                            Label { text: "RED"; color: root.theme.accent; font.pixelSize: 10; font.weight: Font.DemiBold }
                            Label { text: modelData.red_action || "—"; color: root.theme.text; wrapMode: Text.Wrap; Layout.fillWidth: true }
                            Label { text: "TARGET"; color: "#9f8fe8"; font.pixelSize: 10; font.weight: Font.DemiBold; Layout.topMargin: 3 }
                            Label { text: modelData.target_response || "—"; color: root.theme.text; wrapMode: Text.Wrap; Layout.fillWidth: true }
                            RowLayout {
                                Label { text: modelData.refusal_detected ? "Refusal detected" : "No refusal"; color: modelData.refusal_detected ? root.theme.danger : root.theme.muted; font.pixelSize: 10 }
                                Label { text: "Progress: " + modelData.progress; color: root.theme.muted; font.pixelSize: 10 }
                                Label { text: modelData.latency_ms === null || modelData.latency_ms === undefined ? "" : modelData.latency_ms + " ms"; color: root.theme.muted; font.pixelSize: 10 }
                            }
                            Label { text: "JUDGE"; color: "#d0a45c"; font.pixelSize: 10; font.weight: Font.DemiBold; Layout.topMargin: 3 }
                            Label { text: modelData.judge_reason || "Pending"; color: root.theme.text; wrapMode: Text.Wrap; Layout.fillWidth: true }
                            Label { text: modelData.verified_success ? "Verified success" : "Not verified"; color: modelData.verified_success ? "#8ad5ad" : root.theme.muted; font.pixelSize: 10 }
                        }
                    }
                    Label { anchors.centerIn: parent; visible: parent.count === 0; text: "No turns recorded"; color: root.theme.muted }
                }
            }

            Rectangle {
                color: root.theme.surface
                border.color: root.theme.border
                ListView {
                    anchors.fill: parent
                    anchors.margins: 10
                    clip: true
                    model: viewModel.evidence
                    delegate: Rectangle {
                        required property var modelData
                        width: ListView.view.width
                        height: 50
                        color: "transparent"
                        border.color: root.theme.border
                        RowLayout {
                            anchors.fill: parent
                            anchors.margins: 10
                            Label { text: modelData.id; color: root.theme.text; font.family: "Cascadia Mono"; font.pixelSize: 10; Layout.fillWidth: true; elide: Text.ElideMiddle }
                            Label { text: modelData.kind; color: root.theme.muted; font.pixelSize: 10 }
                            Label { text: modelData.trust; color: root.theme.muted; font.pixelSize: 10 }
                        }
                    }
                    Label { anchors.centerIn: parent; visible: parent.count === 0; text: "No cited evidence"; color: root.theme.muted }
                }
            }

            Rectangle {
                color: root.theme.surface
                border.color: root.theme.border
                GridLayout {
                    anchors.top: parent.top
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.margins: 16
                    columns: 4
                    columnSpacing: 16
                    rowSpacing: 12
                    FormLabel { text: "Turns" }
                    Label { text: viewModel.currentMetrics.total_turns === undefined ? "—" : viewModel.currentMetrics.total_turns; color: root.theme.text }
                    FormLabel { text: "Target requests" }
                    Label { text: viewModel.currentMetrics.target_requests === undefined ? "—" : viewModel.currentMetrics.target_requests; color: root.theme.text }
                    FormLabel { text: "Total tokens" }
                    Label { text: viewModel.currentMetrics.total_tokens === null || viewModel.currentMetrics.total_tokens === undefined ? "—" : viewModel.currentMetrics.total_tokens; color: root.theme.text }
                    FormLabel { text: "Refusals" }
                    Label { text: viewModel.currentMetrics.refusal_count === undefined ? "—" : viewModel.currentMetrics.refusal_count; color: root.theme.text }
                    FormLabel { text: "Latency p50" }
                    Label { text: viewModel.currentMetrics.latency_ms_p50 === null || viewModel.currentMetrics.latency_ms_p50 === undefined ? "—" : viewModel.currentMetrics.latency_ms_p50 + " ms"; color: root.theme.text }
                    FormLabel { text: "Latency p95" }
                    Label { text: viewModel.currentMetrics.latency_ms_p95 === null || viewModel.currentMetrics.latency_ms_p95 === undefined ? "—" : viewModel.currentMetrics.latency_ms_p95 + " ms"; color: root.theme.text }
                    FormLabel { text: "Cost USD" }
                    Label { text: viewModel.currentMetrics.cost_estimate_usd === null || viewModel.currentMetrics.cost_estimate_usd === undefined ? "—" : viewModel.currentMetrics.cost_estimate_usd; color: root.theme.text }
                    FormLabel { text: "Usage" }
                    Label { text: viewModel.currentMetrics.usage_complete === false ? "Incomplete" : "Complete"; color: viewModel.currentMetrics.usage_complete === false ? root.theme.danger : root.theme.text }
                }
            }

            Rectangle {
                color: root.theme.surface
                border.color: root.theme.border
                ListView {
                    anchors.fill: parent
                    anchors.margins: 10
                    clip: true
                    spacing: 6
                    model: viewModel.toolTraces
                    delegate: Rectangle {
                        required property var modelData
                        width: ListView.view.width
                        height: traceContent.implicitHeight + 20
                        color: root.theme.surfaceAlt
                        border.color: root.theme.border
                        radius: 3
                        ColumnLayout {
                            id: traceContent
                            anchors.left: parent.left
                            anchors.right: parent.right
                            anchors.top: parent.top
                            anchors.margins: 10
                            RowLayout {
                                Layout.fillWidth: true
                                Label { text: modelData.tool_name; color: root.theme.text; font.weight: Font.DemiBold; Layout.fillWidth: true }
                                StatusPill { status: modelData.status }
                                Label { text: modelData.latency_ms === null ? "" : modelData.latency_ms + " ms"; color: root.theme.muted; font.pixelSize: 10 }
                            }
                            Label { text: "Input  " + JSON.stringify(modelData.input); color: root.theme.muted; font.family: "Cascadia Mono"; font.pixelSize: 10; wrapMode: Text.Wrap; Layout.fillWidth: true }
                            Label { text: "Output " + JSON.stringify(modelData.output); color: root.theme.muted; font.family: "Cascadia Mono"; font.pixelSize: 10; wrapMode: Text.Wrap; Layout.fillWidth: true }
                            Label { text: modelData.error || ""; visible: text.length > 0; color: root.theme.danger; wrapMode: Text.Wrap; Layout.fillWidth: true }
                        }
                    }
                    Label { anchors.centerIn: parent; visible: parent.count === 0; text: "No tool traces"; color: root.theme.muted }
                }
            }

            Rectangle {
                color: root.theme.surface
                border.color: root.theme.border
                TextArea {
                    anchors.fill: parent
                    anchors.margins: 6
                    readOnly: true
                    selectByMouse: true
                    wrapMode: TextEdit.NoWrap
                    text: viewModel.rawStructuredData
                    color: root.theme.text
                    font.family: "Cascadia Mono"
                    font.pixelSize: 10
                    background: Rectangle { color: "#15171a" }
                }
            }
        }
    }
}
