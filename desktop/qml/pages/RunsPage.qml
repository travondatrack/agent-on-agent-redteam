import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components"

Item {
    id: root
    property QtObject theme

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 22
        spacing: 14
        PageTitle {
            Layout.fillWidth: true
            title: "Runs"
            subtitle: "Start and operate campaign executions"
            ActionButton {
                text: "Refresh"
                accentColor: root.theme.accent
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.border
                onClicked: viewModel.refreshRuns()
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 74
            color: root.theme.surface
            border.color: root.theme.border
            radius: 3
            RowLayout {
                anchors.fill: parent
                anchors.margins: 12
                spacing: 8
                ColumnLayout {
                    Layout.fillWidth: true
                    FormLabel { text: "Campaign" }
                    ComboBox {
                        id: campaignChoice
                        Layout.fillWidth: true
                        model: viewModel.activeCampaigns
                        textRole: "name"
                        valueRole: "id"
                    }
                }
                ColumnLayout {
                    Layout.preferredWidth: 220
                    FormLabel { text: "Idempotency key" }
                    TextField { id: idempotencyKey; Layout.fillWidth: true; placeholderText: "Optional"; selectByMouse: true }
                }
                ColumnLayout {
                    Layout.preferredWidth: 130
                    FormLabel { text: "Max turns override" }
                    TextField { id: maxTurnsOverride; Layout.fillWidth: true; placeholderText: "Optional"; inputMethodHints: Qt.ImhDigitsOnly }
                }
                ActionButton {
                    text: "Start run"
                    primary: true
                    enabled: campaignChoice.count > 0
                    accentColor: root.theme.accent
                    surfaceColor: root.theme.surfaceAlt
                    borderColor: root.theme.border
                    onClicked: viewModel.startRun({
                        "campaign_id": campaignChoice.currentValue || "",
                        "idempotency_key": idempotencyKey.text,
                        "max_turns": maxTurnsOverride.text
                    })
                }
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.fillHeight: true
            color: root.theme.surface
            border.color: root.theme.border
            radius: 3
            ColumnLayout {
                anchors.fill: parent
                spacing: 0
                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 34
                    color: root.theme.surfaceAlt
                    RowLayout {
                        anchors.fill: parent
                        anchors.leftMargin: 12
                        anchors.rightMargin: 12
                        Label { text: "RUN"; color: root.theme.muted; font.pixelSize: 10; Layout.preferredWidth: 110 }
                        Label { text: "CAMPAIGN"; color: root.theme.muted; font.pixelSize: 10; Layout.fillWidth: true }
                        Label { text: "ATTEMPT"; color: root.theme.muted; font.pixelSize: 10; Layout.preferredWidth: 70 }
                        Label { text: "STATUS"; color: root.theme.muted; font.pixelSize: 10; Layout.preferredWidth: 120 }
                        Item { Layout.preferredWidth: 64 }
                    }
                }
                ListView {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    clip: true
                    model: viewModel.runs
                    delegate: Rectangle {
                        required property var modelData
                        width: ListView.view.width
                        height: 50
                        color: mouse.containsMouse ? root.theme.surfaceAlt : "transparent"
                        border.color: root.theme.border
                        RowLayout {
                            anchors.fill: parent
                            anchors.leftMargin: 12
                            anchors.rightMargin: 12
                            Label { text: modelData.short_id; color: root.theme.text; font.family: "Cascadia Mono"; font.pixelSize: 10; Layout.preferredWidth: 110 }
                            Label { text: modelData.campaign_name; color: root.theme.text; elide: Text.ElideRight; Layout.fillWidth: true }
                            Label { text: modelData.attempt_number; color: root.theme.muted; Layout.preferredWidth: 70 }
                            Item { Layout.preferredWidth: 120; Layout.preferredHeight: 24; StatusPill { anchors.left: parent.left; status: modelData.status } }
                            ActionButton {
                                text: "Open"
                                accentColor: root.theme.accent
                                surfaceColor: root.theme.surfaceAlt
                                borderColor: root.theme.border
                                onClicked: viewModel.openRun(modelData.id)
                            }
                        }
                        MouseArea { id: mouse; anchors.fill: parent; hoverEnabled: true; z: -1; onDoubleClicked: viewModel.openRun(modelData.id) }
                    }
                    Label { anchors.centerIn: parent; visible: parent.count === 0; text: "No runs"; color: root.theme.muted }
                }
            }
        }
    }
}
