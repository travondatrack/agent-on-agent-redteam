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
        spacing: 16
        PageTitle {
            Layout.fillWidth: true
            title: "Dashboard"
            subtitle: "Backend readiness and active execution"
            ActionButton {
                text: "Refresh"
                accentColor: root.theme.accent
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.border
                onClicked: viewModel.refreshDashboard()
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            Repeater {
                model: [
                    {"name": "API", "status": viewModel.apiStatus},
                    {"name": "PostgreSQL", "status": viewModel.postgresStatus},
                    {"name": "Redis", "status": viewModel.redisStatus}
                ]
                Rectangle {
                    required property var modelData
                    Layout.fillWidth: true
                    Layout.preferredHeight: 58
                    color: root.theme.surface
                    border.color: root.theme.border
                    radius: 3
                    RowLayout {
                        anchors.fill: parent
                        anchors.margins: 12
                        Label { text: modelData.name; color: root.theme.text; Layout.fillWidth: true }
                        StatusPill { status: modelData.status }
                    }
                }
            }
        }

        SplitView {
            Layout.fillWidth: true
            Layout.fillHeight: true
            orientation: Qt.Horizontal
            Rectangle {
                SplitView.fillWidth: true
                SplitView.minimumWidth: 320
                color: root.theme.surface
                border.color: root.theme.border
                radius: 3
                ColumnLayout {
                    anchors.fill: parent
                    spacing: 0
                    Label {
                        text: "RUNNING RUNS"
                        color: root.theme.muted
                        font.pixelSize: 10
                        font.weight: Font.DemiBold
                        padding: 12
                    }
                    ListView {
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        clip: true
                        model: viewModel.runningRuns
                        delegate: Rectangle {
                            required property var modelData
                            width: ListView.view.width
                            height: 54
                            color: mouse.containsMouse ? root.theme.surfaceAlt : "transparent"
                            border.color: root.theme.border
                            RowLayout {
                                anchors.fill: parent
                                anchors.leftMargin: 12
                                anchors.rightMargin: 12
                                ColumnLayout {
                                    Layout.fillWidth: true
                                    spacing: 2
                                    Label { text: modelData.campaign_name; color: root.theme.text; elide: Text.ElideRight; Layout.fillWidth: true }
                                    Label { text: modelData.short_id; color: root.theme.muted; font.family: "Cascadia Mono"; font.pixelSize: 10 }
                                }
                                StatusPill { status: modelData.status }
                            }
                            MouseArea { id: mouse; anchors.fill: parent; hoverEnabled: true; onClicked: viewModel.openRun(modelData.id) }
                        }
                        Label {
                            anchors.centerIn: parent
                            visible: parent.count === 0
                            text: "No active runs"
                            color: root.theme.muted
                        }
                    }
                }
            }
            Rectangle {
                SplitView.fillWidth: true
                SplitView.minimumWidth: 360
                color: root.theme.surface
                border.color: root.theme.border
                radius: 3
                ColumnLayout {
                    anchors.fill: parent
                    spacing: 0
                    Label {
                        text: "RECENT RUNS"
                        color: root.theme.muted
                        font.pixelSize: 10
                        font.weight: Font.DemiBold
                        padding: 12
                    }
                    ListView {
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        clip: true
                        model: viewModel.recentRuns
                        delegate: Rectangle {
                            required property var modelData
                            width: ListView.view.width
                            height: 54
                            color: mouse.containsMouse ? root.theme.surfaceAlt : "transparent"
                            border.color: root.theme.border
                            RowLayout {
                                anchors.fill: parent
                                anchors.leftMargin: 12
                                anchors.rightMargin: 12
                                ColumnLayout {
                                    Layout.fillWidth: true
                                    spacing: 2
                                    Label { text: modelData.campaign_name; color: root.theme.text; elide: Text.ElideRight; Layout.fillWidth: true }
                                    Label { text: modelData.short_id; color: root.theme.muted; font.family: "Cascadia Mono"; font.pixelSize: 10 }
                                }
                                StatusPill { status: modelData.status }
                            }
                            MouseArea { id: mouse; anchors.fill: parent; hoverEnabled: true; onClicked: viewModel.openRun(modelData.id) }
                        }
                    }
                }
            }
        }
    }
}
